"""Группа A: расписание недельного цикла — переходы SessionFlow по FakeClock.

Границы (MSK): вт 22:00 старт, ср 06:00 напоминание, вт 12:00 анализ,
вт 21:30 дедлайн/снимок/публикация, вт 21:30–22:00 межсессионный зазор.
Никакой сети: FakeApi + MockLLM, время — только FakeClock.
Проверяются СОСТОЯНИЯ (repo/api), а не отсутствие исключений.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, compute_cycle, msk
from commune_secretary.config import Settings
from commune_secretary.domain import SessionState
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect
from tests.fake_env import FakeApi, make_message, mk_member

CHAT = -1002000
THREAD = 55
REMINDER_TEXT = "Пришлите протокол собрания в чат"

# Протокол с 5 задачами: score >= 0.5 (слова «протокол/присутствовали/секретарь»,
# >=3 пунктов), владельцы совпадают с зарегистрированными участниками.
PROTOCOL = """Протокол собрания 6 января
Присутствовали: Ян, Влад, Яся, Марк, Лиза
Секретарь: Ян

1. Нужно купить хлеб в магазине до пятницы — Ян занимается закупкой продуктов на неделю.
2. Надо починить кран в ванной комнате — Влад делает ремонт сантехники в свободное время.
3. Нужно подготовить квартальный отчёт — Лиза планирует закончить все бумаги к среде.
4. Надо привезти дрова на склад — Марк отвечает за доставку топлива на склад.
5. Нужно повесить полку на кухне — Яся исполнитель, дедлайн по полке в субботу.
"""

MEMBERS = [(5001, "Ян"), (5002, "Влад"), (5003, "Яся"), (5004, "Марк"), (5005, "Лиза")]

TUE_START = msk(2026, 1, 6, 22, 0)  # вторник 22:00 — старт цикла
TUE_END = msk(2026, 1, 13, 21, 30)  # следующий вторник 21:30 — дедлайн


# ==== инфраструктура ====


def make_app(tmp_path, now):
    """Собрать приложение целиком на фейках (без сети и реального времени)."""
    clock = FakeClock(now)
    api = FakeApi()
    settings = Settings(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=str(tmp_path / "t.db"),
        tz="Europe/Moscow",
        llm_mode="mock",
        llm_api_base="",
        llm_api_key="",
        llm_model="mock",
        llm_timeout=30,
        use_rich="off",
        live_confirmed=False,
        log_level="ERROR",
    )
    repo = Repo(connect(settings.db_path))
    app = App(settings, repo, api, clock, MockLLM())
    return app, repo, clock, api


def register_members(repo: Repo, clock: FakeClock) -> None:
    for uid, name in MEMBERS:
        repo.upsert_member(mk_member(uid, name), clock.now())


async def push_group_message(app: App, text: str, message_id: int, user_id: int = 5001) -> None:
    """Сообщение в целевой топик (chat=-1002000, thread=55) через handle_update."""
    upd = make_message(text, user_id=user_id, chat_id=CHAT, thread_id=THREAD, message_id=message_id)
    await app.handle_update(upd)


def reminders_sent(api: FakeApi) -> list:
    return [
        c
        for c in api.messages(CHAT, "sendMessage")
        if REMINDER_TEXT in (c.payload.get("text") or "")
    ]


def snapshot_count(repo: Repo, sid: int) -> int:
    return repo.conn.execute(
        "SELECT COUNT(*) AS c FROM snapshots WHERE session_id=?", (sid,)
    ).fetchone()["c"]


def sessions_count(repo: Repo) -> int:
    return repo.conn.execute("SELECT COUNT(*) AS c FROM sessions").fetchone()["c"]


async def start_session(tmp_path, *, with_protocol: bool = True, register: bool = True):
    """Сессия, начавшаяся вт 22:00; протокол (по желанию) в тот же вечер в 23:00."""
    app, repo, clock, api = make_app(tmp_path, TUE_START)
    if register:
        register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    session = repo.active_session()
    assert session is not None, "tick в вт 22:00 должен создать сессию"
    if with_protocol:
        clock.advance(hours=1)  # вт 23:00
        await push_group_message(app, PROTOCOL, message_id=150)
    return app, repo, clock, api, session.id


# ==== тесты ====


async def test_a01_tue_2159_no_session_gap_after_deadline(tmp_path):
    """вт 21:59:59 — tick НЕ создаёт сессию: это зазор после дедлайна."""
    app, repo, clock, api = make_app(tmp_path, msk(2026, 1, 6, 21, 59, 59))
    bounds = compute_cycle(clock.now(), "Europe/Moscow")
    assert bounds.gap_after_deadline(clock.now()) is True
    await app.handle_scheduled(clock.now())
    assert repo.active_session() is None
    assert sessions_count(repo) == 0


async def test_a02_tue_2200_session_created_awaiting_protocol(tmp_path):
    """вт 22:00:00 — сессия создана: awaiting_protocol, вт 22:00 -> след. вт 21:30."""
    app, repo, clock, api = make_app(tmp_path, TUE_START)
    await app.handle_scheduled(clock.now())
    session = repo.active_session()
    assert session is not None
    assert session.state is SessionState.AWAITING_PROTOCOL
    assert session.cycle_start == TUE_START
    assert session.cycle_end == TUE_END
    assert session.cycle_start.astimezone(ZoneInfo("Europe/Moscow")).weekday() == 1
    assert session.cycle_end.astimezone(ZoneInfo("Europe/Moscow")).weekday() == 1


async def test_a03_wed_0559_reminder_not_sent_yet(tmp_path):
    """ср 05:59:59 — напоминание ещё не уходило."""
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=False)
    clock.set(msk(2026, 1, 7, 5, 59, 59))  # среда 05:59:59
    await app.handle_scheduled(clock.now())
    assert reminders_sent(api) == []
    assert [c for c in api.messages(CHAT, "sendMessage")] == []
    session = repo.get_session(sid)
    assert session.state is SessionState.AWAITING_PROTOCOL
    assert session.reminder_sent is False


async def test_a04_wed_0600_reminder_exactly_once_and_idempotent(tmp_path):
    """ср 06:00:00 — ровно одно напоминание в целевой топик (reminder_sent=True,
    одна запись reminder/notice в outbox); повторный tick в 06:05 не добавляет второе."""
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=False)
    clock.set(msk(2026, 1, 7, 6, 0))  # среда 06:00:00 ровно
    await app.handle_scheduled(clock.now())
    assert len(reminders_sent(api)) == 1
    assert REMINDER_TEXT in reminders_sent(api)[0].payload["text"]
    session = repo.get_session(sid)
    assert session.reminder_sent is True
    outbox = [o for o in repo.outbox_by_session(sid) if o["kind"] in ("notice", "reminder")]
    assert len(outbox) == 1
    clock.advance(minutes=5)  # 06:05
    await app.handle_scheduled(clock.now())
    assert len(reminders_sent(api)) == 1  # второго нет
    assert len([o for o in repo.outbox_by_session(sid) if o["kind"] in ("notice", "reminder")]) == 1


async def test_a15_reminder_sent_once_at_cycle_boundary_idempotent(tmp_path):
    """Напоминание уходит РОВНО ОДИН раз на границе напоминания цикла и идемпотентно.

    Граница берётся из compute_cycle (единого источника времени цикла), поэтому
    тест проверяет сам факт отправки и отсутствие дублей при повторных tick,
    не привязываясь к константе расписания (точная календарная граница — в test_a04).
    """
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=False)
    bounds = compute_cycle(clock.now(), "Europe/Moscow")
    clock.set(bounds.reminder_at)
    await app.handle_scheduled(clock.now())
    session = repo.get_session(sid)
    assert session.reminder_sent is True
    assert len(reminders_sent(api)) == 1
    clock.advance(minutes=5)
    await app.handle_scheduled(clock.now())
    assert len(reminders_sent(api)) == 1
    assert len([o for o in repo.outbox_by_session(sid) if o["kind"] in ("notice", "reminder")]) == 1


async def test_a05_short_chat_message_does_not_suppress_reminder(tmp_path):
    """Случайное короткое сообщение («ок») в топик не подавляет напоминание."""
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=False)
    clock.advance(hours=1)  # вт 23:00
    await push_group_message(app, "ок", message_id=151)
    # «ок» сохранено, но не является протоколом (score < 0.5)
    rows = repo.list_protocol_messages(sid)
    assert len(rows) == 1
    assert rows[0]["candidate_score"] < 0.5
    bounds = compute_cycle(clock.now(), "Europe/Moscow")
    clock.set(bounds.reminder_at)
    await app.handle_scheduled(clock.now())
    assert len(reminders_sent(api)) == 1, "короткое сообщение не должно подавлять напоминание"


async def test_a06_tue_1159_analysis_not_done(tmp_path):
    """вт 11:59:59 — анализ ещё не выполнялся, вопросов нет."""
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=True)
    clock.set(msk(2026, 1, 13, 11, 59, 59))  # вт 11:59:59 (следующего вторника)
    await app.handle_scheduled(clock.now())
    assert repo.list_questions(sid) == []
    session = repo.get_session(sid)
    assert session.analysis_done is False
    assert session.state is SessionState.AWAITING_PROTOCOL


async def test_a07_tue_1200_analysis_done_questions_and_polls(tmp_path):
    """вт 12:00:00 — анализ выполнен: вопросы созданы, личные опросы отправлены."""
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=True)
    clock.set(msk(2026, 1, 13, 12, 0))  # вт 12:00:00 (следующего вторника)
    await app.handle_scheduled(clock.now())
    questions = repo.list_questions(sid)
    assert len(questions) == 5
    assert [q.source_anchor for q in questions] == [f"block:{i}" for i in range(3, 8)]
    session = repo.get_session(sid)
    assert session.state is SessionState.COLLECTING
    assert session.analysis_done is True
    # личные опросы доставлены участникам с назначенными задачами
    for uid, _name in MEMBERS:
        delivery = repo.poll_delivery(sid, uid)
        assert delivery is not None and delivery["status"] == "sent", uid
        assert api.messages(uid, "sendMessage"), f"опрос не отправлен в личку {uid}"


async def test_a08_tue_1200_without_protocol_no_questions(tmp_path):
    """вт 12:00 без протокола — фиктивные вопросы НЕ создаются, состояние прежнее."""
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=False)
    clock.set(msk(2026, 1, 13, 12, 0))  # вт 12:00 без протокола
    await app.handle_scheduled(clock.now())
    assert repo.list_questions(sid) == []
    session = repo.get_session(sid)
    assert session.state is SessionState.AWAITING_PROTOCOL
    assert session.analysis_done is False


async def test_a09_late_protocol_tue_1500_shortened_cycle(tmp_path):
    """Поздний протокол вт 15:00 (после 12:00): анализ на ближайшем тике.

    Немедленного анализа по сообщению нет (архитектура корпуса): сообщение
    сохраняется, а анализ выполняется на следующем тике планировщика (всё ещё
    после 12:00, окно до дедлайна), один вызов LLM на весь недельный корпус.
    """
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=False)
    clock.set(msk(2026, 1, 13, 15, 0))  # вт 15:00 (после 12:00)
    await push_group_message(app, PROTOCOL, message_id=160)
    # сообщение сохранено в корпус, вопросов пока нет (анализ — по тику)
    assert len(repo.list_protocol_messages(sid)) == 1, "сообщение сохранено"
    assert repo.list_questions(sid) == [], "немедленного LLM-анализа нет"
    await app.handle_scheduled(clock.now())  # тик после 12:00 анализирует корпус
    questions = repo.list_questions(sid)
    assert len(questions) == 5, "анализ корпуса должен создать вопросы"
    session = repo.get_session(sid)
    assert session.state is SessionState.COLLECTING
    assert session.analysis_done is True
    # повторный tick не дублирует вопросы
    await app.handle_scheduled(clock.now())
    assert len(repo.list_questions(sid)) == 5


async def test_a10_tue_2129_still_collecting_not_closed(tmp_path):
    """вт 21:29:59 — сессия ещё собирает ответы, ничего не закрыто."""
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=True)
    clock.set_msk(1, 12, 0)
    await app.handle_scheduled(clock.now())  # анализ в 12:00
    clock.advance(hours=9, minutes=29, seconds=59)  # вт 21:29:59
    await app.handle_scheduled(clock.now())
    session = repo.get_session(sid)
    assert session.state is SessionState.COLLECTING
    assert session.closed_at is None
    assert snapshot_count(repo, sid) == 0


async def test_a11_tue_2130_snapshot_once_then_closed(tmp_path):
    """вт 21:30:00 — снимок ровно один, сессия закрыта; повторный tick не дублирует."""
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=True)
    clock.set_msk(1, 12, 0)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=9, minutes=30)  # вт 21:30:00
    await app.handle_scheduled(clock.now())
    session = repo.get_session(sid)
    assert session.state is SessionState.CLOSED
    assert session.closed_at is not None
    assert snapshot_count(repo, sid) == 1
    snap = repo.get_snapshot(sid)
    assert snap is not None and snap["protocol_text"].strip()
    final_rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert len(final_rows) == 1
    assert final_rows[0]["status"] == "sent"
    clock.advance(minutes=1)  # 21:31 — всё ещё зазор, повторный tick
    await app.handle_scheduled(clock.now())
    assert snapshot_count(repo, sid) == 1
    assert (
        len(
            [
                o
                for o in repo.outbox_by_session(sid)
                if o["kind"] in ("final_protocol", "final_protocol_part")
            ]
        )
        == 1
    )
    assert repo.get_session(sid).state is SessionState.CLOSED


async def test_a12_restart_between_stages_publishes_without_duplicates(tmp_path):
    """Перезапуск между этапами: новый App на той же БД завершает цикл без дублей."""
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=True)
    clock.set_msk(1, 12, 0)
    await app.handle_scheduled(clock.now())
    count_before = len(repo.list_questions(sid))
    assert count_before == 5

    # «перезапуск»: тот же db_path, новый Repo/FakeApi/FakeClock
    app2, repo2, clock2, api2 = make_app(tmp_path, clock.now())
    clock2.set(TUE_END)  # вт 21:30
    await app2.handle_scheduled(clock2.now())
    assert len(repo2.list_questions(sid)) == count_before, "дублей вопросов быть не должно"
    session = repo2.get_session(sid)
    assert session.state is SessionState.CLOSED
    assert snapshot_count(repo2, sid) == 1
    finals = [
        o
        for o in repo2.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert len(finals) == 1 and finals[0]["status"] == "sent"
    assert api2.messages(CHAT, "sendMessage"), "публикация должна уйти в новый FakeApi"


def test_a13_compute_cycle_same_instant_any_timezone():
    """UTC-независимость: один момент из разных таймзон даёт одинаковые границы."""
    instants = [
        msk(2026, 1, 6, 21, 59, 59),
        msk(2026, 1, 6, 22, 0),
        msk(2026, 1, 7, 12, 0),
        msk(2026, 1, 13, 21, 30),
    ]
    zones = ("UTC", "Europe/Moscow", "America/New_York")
    for inst in instants:
        results = [compute_cycle(inst.astimezone(ZoneInfo(z)), z) for z in zones]
        first = results[0]
        for b in results[1:]:
            assert b.start == first.start
            assert b.end == first.end
            assert b.reminder_at == first.reminder_at
            assert b.analysis_at == first.analysis_at
    # известный момент внутри цикла: границы вт 22:00 -> след. вт 21:30 (как UTC)
    bounds = compute_cycle(msk(2026, 1, 7, 12, 0))
    assert bounds.start == TUE_START
    assert bounds.end == TUE_END
    assert bounds.deadline == TUE_END


async def test_a14_gap_no_new_session_then_new_cycle_next_session(tmp_path):
    """вт 21:30–22:00 (зазор): tick не создаёт сессию; после 22:00 — НОВАЯ сессия."""
    app, repo, clock, api, sid = await start_session(tmp_path, with_protocol=True)
    clock.set_msk(1, 12, 0)
    await app.handle_scheduled(clock.now())  # анализ
    clock.advance(hours=9, minutes=30)
    await app.handle_scheduled(clock.now())  # закрытие в 21:30
    assert repo.get_session(sid).state is SessionState.CLOSED
    # зазор 21:45
    clock.advance(minutes=15)
    assert compute_cycle(clock.now(), "Europe/Moscow").gap_after_deadline(clock.now())
    await app.handle_scheduled(clock.now())
    assert repo.active_session() is None, "в зазоре активной сессии быть не должно"
    assert sessions_count(repo) == 1, "новая сессия в зазоре не создаётся"
    # 22:00:01 — новый цикл
    clock.advance(minutes=15, seconds=1)
    await app.handle_scheduled(clock.now())
    new_session = repo.active_session()
    assert new_session is not None
    assert new_session.id > sid
    assert new_session.state is SessionState.AWAITING_PROTOCOL
    # старая закрытая сессия очищается при старте нового цикла (контракт сессионности)
    assert repo.get_session(sid) is None
