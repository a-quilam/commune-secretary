"""Группа E: завершение сессии и публикация (снимок, рендер, outbox, повторы, очистка).

Путь ускоренный: сессия создаётся вручную (COLLECTING), протокол кладётся в топик
через приложение, вопросы вставляются с якорями "block:i" из parser.extract_blocks.
Дедлайн — вт 21:30 MSK; публикация сразу после фиксации. Без сети (FakeApi).
"""

from __future__ import annotations

import re

import pytest

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, compute_cycle, msk
from commune_secretary.config import Settings
from commune_secretary.domain import (
    Category,
    ForwardEvent,
    SessionState,
    Status,
)
from commune_secretary.llm.mock import MockLLM
from commune_secretary.parser import extract_blocks
from commune_secretary.renderer import preserve_check
from commune_secretary.storage import Repo, connect
from commune_secretary.tg.api import TelegramError
from tests.fake_env import FakeApi, make_message, mk_member

CHAT = -1002000
THREAD = 55

PROTOCOL = """Протокол собрания 6 января
Присутствовали: Ян, Влад, Яся, Марк, Лиза
Секретарь: Ян

1. Нужно купить хлеб в магазине до пятницы — Ян занимается закупкой продуктов на неделю.
2. Надо починить кран в ванной комнате — Влад делает ремонт сантехники в свободное время.
3. Нужно подготовить квартальный отчёт — Лиза планирует закончить все бумаги к среде.
4. Надо привезти дрова на склад — Марк отвечает за доставку топлива на склад.
5. Нужно повесить полку на кухне — Яся исполнитель, дедлайн по полке в субботу.
"""

TUE_START = msk(2026, 1, 6, 22, 0)
TUE_END = msk(2026, 1, 13, 21, 30)

# Пункты протокола -> anchor'ы block:3..block:7
NEEDLES = ["хлеб", "кран", "отчёт", "дрова", "полку"]
ASSIGNEES = [(5001, "Ян"), (5002, "Влад"), (5005, "Лиза"), (5004, "Марк"), (5003, "Яся")]

# Нумерованный пункт («1. …») — по нему длинный протокол превращается в вопросы.
_NUM_MARK_RE = re.compile(r"^\s*\d{1,3}[.)]\s+")


def long_protocol(n: int = 40) -> str:
    """Протокол длиннее 4096 символов (40 пунктов)."""
    lines = [
        "Протокол собрания 6 января",
        "Присутствовали: Ян, Влад, Яся, Марк, Лиза",
        "Секретарь: Ян",
        "",
    ]
    for i in range(1, n + 1):
        lines.append(
            f"{i}. Нужно купить материал номер {i} для ремонта в комнате {i} — "
            f"Ян занимается закупкой и привезёт всё к пятнице, дедлайн по позиции {i} подтверждён."
        )
    return "\n".join(lines)


class FlakyApi(FakeApi):
    """FakeApi с управляемыми сбоями прямых вызовов send_document/send_message.

    Нужен для сценариев повтора доставки (e09/e10): первые N вызовов заданного
    метода бросают TelegramError, дальше — обычное поведение.
    """

    def __init__(self, fail_plan: dict[str, int]):
        super().__init__()
        self._remaining = dict(fail_plan)

    async def send_document(self, *args, **kwargs):
        if self._remaining.get("sendDocument", 0) > 0:
            self._remaining["sendDocument"] -= 1
            raise TelegramError(500, "x")
        return await super().send_document(*args, **kwargs)

    async def send_message(self, *args, **kwargs):
        if self._remaining.get("sendMessage", 0) > 0:
            self._remaining["sendMessage"] -= 1
            raise TelegramError(500, "x")
        return await super().send_message(*args, **kwargs)


# ==== инфраструктура ====


def make_app(tmp_path, now, api: FakeApi | None = None):
    clock = FakeClock(now)
    api = api or FakeApi()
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


async def seed(
    tmp_path,
    *,
    protocol_text: str | None = PROTOCOL,
    state: SessionState = SessionState.COLLECTING,
    api: FakeApi | None = None,
):
    """Сессия ручной сборки + протокол в топик + разбор на блоки."""
    app, repo, clock, api = make_app(tmp_path, TUE_START, api=api)
    for uid, name in [(5001, "Ян"), (5002, "Влад"), (5003, "Яся"), (5004, "Марк"), (5005, "Лиза")]:
        repo.upsert_member(mk_member(uid, name), clock.now())
    bounds = compute_cycle(clock.now(), "Europe/Moscow")
    sid = repo.create_session(bounds.start, bounds.end, state, clock.now()).id
    if protocol_text:
        upd = make_message(
            protocol_text, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=101
        )
        await app.handle_update(upd)
    blocks = extract_blocks(protocol_text) if protocol_text else []
    return app, repo, clock, api, sid, blocks


def add_question(
    repo: Repo,
    sid: int,
    blocks,
    needle: str,
    *,
    at,
    status=Status.NO_ANSWER,
    category: Category = Category.TASK,
    assignee_id=None,
    assignee_name=None,
    **extra,
) -> int:
    b = next(b for b in blocks if needle in b.text)
    return repo.insert_question(
        sid,
        b.index - 2,  # пункты начинаются с block:3 -> local_no 1
        source_anchor=f"block:{b.index}",
        source_text=b.text,
        category=category,
        assignee_id=assignee_id,
        assignee_name=assignee_name,
        at=at,
        status=status,
        **extra,
    )


def add_all_questions(repo: Repo, sid: int, blocks, *, at, status=Status.DONE) -> int:
    """Добавить КАЖДЫЙ нумерованный пункт длинного протокола как вопрос.

    Нужно, чтобы сводка (а не дословный исходник) перевалила лимит 4096:
    в новом формате длину сводки задают именно вопросы с их статусами.
    """
    n = 0
    for b in blocks:
        if _NUM_MARK_RE.match(b.text):
            add_question(
                repo,
                sid,
                blocks,
                b.text[:30],
                at=at,
                assignee_id=5001,
                assignee_name="Ян",
                status=status,
            )
            n += 1
    return n


def close_at_deadline(app: App, clock: FakeClock, minutes: int = 0):
    clock.set(TUE_END)
    clock.advance(minutes=minutes)
    return app.handle_scheduled(clock.now())


def final_rows(repo: Repo, sid: int) -> list[dict]:
    """Итоговый протокол в outbox: одна запись final_protocol ИЛИ N частей."""
    rows = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    return rows


def final_text(repo: Repo, sid: int) -> str:
    rows = final_rows(repo, sid)
    assert rows, "итоговый протокол должен быть в outbox"
    return rows[0]["payload"]["text"]


def segment_for(text: str, needle: str, next_needle: str | None) -> str:
    """Кусок документа от блока с needle до следующего блока (статусные строки)."""
    start = text.find(needle)
    assert start >= 0, f"блок {needle!r} не найден в документе"
    end = text.find(next_needle, start) if next_needle else len(text)
    return text[start : end if end > start else len(text)]


def db_count(repo: Repo, table: str, sid: int) -> int:
    return repo.conn.execute(
        f"SELECT COUNT(*) AS c FROM {table} WHERE session_id=?", (sid,)
    ).fetchone()["c"]


# ==== тесты ====


async def test_e01_all_answered_markers_and_responsible(tmp_path):
    """Все ответили: каждый вопрос получает свой статус и «Ответственный:»."""
    app, repo, clock, api, sid, blocks = await seed(tmp_path)
    statuses = [
        Status.DONE,
        Status.IN_PROGRESS,
        Status.UNCHANGED,
        Status.BLOCKED,
        Status.NEEDS_DECISION,
    ]
    qids = []
    for needle, (uid, name), st in zip(NEEDLES, ASSIGNEES, statuses, strict=False):
        qid = add_question(
            repo, sid, blocks, needle, at=clock.now(), assignee_id=uid, assignee_name=name
        )
        repo.update_question(qid, status=st, answered_at=clock.now())
        qids.append(qid)
    await close_at_deadline(app, clock)
    text = final_text(repo, sid)
    # статусы — единый словарь domain.Status (icon/title), без изобретённых иконок
    for st in statuses:
        assert f"Статус: {st.icon} {st.title}" in text, st
    assert text.count("Ответственный:") == 5
    assert [repo.get_question(q).status for q in qids] == statuses


async def test_e02_no_answers_shown(tmp_path):
    """Никто не ответил: у каждого вопроса «⚪ Нет ответа»."""
    app, repo, clock, api, sid, blocks = await seed(tmp_path)
    for needle, (uid, name) in zip(NEEDLES, ASSIGNEES, strict=False):
        add_question(repo, sid, blocks, needle, at=clock.now(), assignee_id=uid, assignee_name=name)
    await close_at_deadline(app, clock)
    text = final_text(repo, sid)
    tasks_zone = text.split("ЗАДАЧИ", 1)[1].split("ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ", 1)[0]
    assert tasks_zone.count("Статус: ⚪ Нет ответа") == 5


async def test_e03_partial_answers_responsible_named(tmp_path):
    """Частично ответили: у неотвеченных указан «Ответственный: <имя>»."""
    app, repo, clock, api, sid, blocks = await seed(tmp_path)
    q1 = add_question(
        repo, sid, blocks, NEEDLES[0], at=clock.now(), assignee_id=5001, assignee_name="Ян"
    )
    repo.update_question(q1, status=Status.DONE, answered_at=clock.now())
    add_question(
        repo, sid, blocks, NEEDLES[1], at=clock.now(), assignee_id=5002, assignee_name="Влад"
    )
    add_question(
        repo, sid, blocks, NEEDLES[2], at=clock.now(), assignee_id=5005, assignee_name="Лиза"
    )
    await close_at_deadline(app, clock)
    text = final_text(repo, sid)
    seg2 = segment_for(text, NEEDLES[1], NEEDLES[2])
    seg3 = segment_for(text, NEEDLES[2], NEEDLES[3])
    assert "⚪" in seg2 and "Ответственный: Влад" in seg2
    assert "⚪" in seg3 and "Ответственный: Лиза" in seg3
    assert "✅" in segment_for(text, NEEDLES[0], NEEDLES[1])


async def test_e04_forwarded_question_shows_last_addressee(tmp_path):
    """Передача вопроса: в тексте имя НОВОГО адресата (последний в forward_history)."""
    app, repo, clock, api, sid, blocks = await seed(tmp_path)
    q1 = add_question(
        repo, sid, blocks, NEEDLES[0], at=clock.now(), assignee_id=5001, assignee_name="Ян"
    )
    repo.update_question(
        q1,
        assignee_id=5003,
        assignee_name="Яся",
        forward_history=[ForwardEvent(from_user=5001, to_user=5003, to_name="Яся", at=clock.now())],
    )
    await close_at_deadline(app, clock)
    text = final_text(repo, sid)
    seg = segment_for(text, NEEDLES[0], NEEDLES[1])
    assert "Ответственный: Яся" in seg
    assert "Ответственный: Ян" not in seg


async def test_e05_not_task_discussion_no_no_answer_line(tmp_path):
    """«Это не задача» (discussion): вопрос уходит в раздел «ОБСУЖДЕНИЯ» —
    не остаётся в «ЗАДАЧИ» и не выглядит решением."""
    app, repo, clock, api, sid, blocks = await seed(tmp_path)
    q1 = add_question(
        repo, sid, blocks, NEEDLES[0], at=clock.now(), assignee_id=5001, assignee_name="Ян"
    )
    repo.update_question(q1, not_task=1, category=Category.DISCUSSION)
    for needle, (uid, name) in zip(NEEDLES[1:], ASSIGNEES[1:], strict=False):
        add_question(repo, sid, blocks, needle, at=clock.now(), assignee_id=uid, assignee_name=name)
    await close_at_deadline(app, clock)
    text = final_text(repo, sid)
    tasks_zone = text.split("ЗАДАЧИ", 1)[1].split("ПОВЕСТКА И ОБЩИЕ РЕШЕНИЯ", 1)[0]
    assert NEEDLES[0] not in tasks_zone, "not_task-вопрос не должен остаться в разделе задач"
    disc_zone = text.split("ОБСУЖДЕНИЯ", 1)[1].split("КТО НЕ ОТВЕТИЛ", 1)[0]
    assert NEEDLES[0] in disc_zone, "не-задача в разделе обсуждений"
    # обсуждение не приписано разделу общих решений
    assert "🗳️" not in disc_zone


async def test_e06_long_protocol_sent_as_document(tmp_path):
    """Сводка > 4096 символов: отправляется файлом, filename protocol_*;
    дословный исходник — отдельным приложением."""
    app, repo, clock, api, sid, blocks = await seed(tmp_path, protocol_text=long_protocol())
    n = add_all_questions(repo, sid, blocks, at=clock.now())
    assert n == 40, "все пункты длинного протокола стали вопросами"
    await close_at_deadline(app, clock)
    docs = api.messages(CHAT, "sendDocument")
    assert docs, "длинная сводка должна уйти файлом"
    summary_docs = [d for d in docs if "protocol_source_" not in d.payload["filename"]]
    assert summary_docs, "сводка должна уйти файлом, а не только исходник"
    summary_doc = summary_docs[0]
    assert summary_doc.payload["filename"].startswith("protocol_")
    assert summary_doc.payload["message_thread_id"] == THREAD
    body = summary_doc.payload["document"].decode("utf-8")
    assert body.startswith("📋 Актуализированный протокол")
    assert body.count("Ответственный:") == 40
    assert "ЗАДАЧИ" in body
    # исходник приложен отдельным файлом с дословным текстом
    source_docs = [d for d in docs if "protocol_source_" in d.payload["filename"]]
    assert source_docs, "исходник должен идти отдельным приложением"
    src = source_docs[0].payload["document"].decode("utf-8")
    assert "материал номер 40" in src
    assert "Ответственный:" not in src, "исходник дословный, без статусных строк"
    rows = final_rows(repo, sid)
    assert len(rows) == 1 and rows[0]["status"] == "sent"


async def test_e07_short_protocol_sent_as_message(tmp_path):
    """Короткая сводка: обычный sendMessage; исходник — отдельным файлом."""
    app, repo, clock, api, sid, blocks = await seed(tmp_path)
    add_question(
        repo,
        sid,
        blocks,
        NEEDLES[0],
        at=clock.now(),
        assignee_id=5001,
        assignee_name="Ян",
        status=Status.IN_PROGRESS,
    )
    await close_at_deadline(app, clock)
    docs = api.messages(CHAT, "sendDocument")
    assert len(docs) == 1 and "protocol_source_" in docs[0].payload["filename"], (
        "документом идёт только исходник; сводка — сообщением"
    )
    msgs = api.messages(CHAT, "sendMessage")
    assert msgs, "короткая сводка должна уйти сообщением"
    assert "📋 Актуализированный протокол" in msgs[0].payload["text"]
    assert msgs[0].payload["text"] == final_text(repo, sid)


async def test_e08_preserve_check_and_original_lines_kept(tmp_path):
    """Сохранность: preserve_check ok; все строки протокола — в исходнике."""
    app, repo, clock, api, sid, blocks = await seed(tmp_path)
    add_question(
        repo,
        sid,
        blocks,
        NEEDLES[0],
        at=clock.now(),
        assignee_id=5001,
        assignee_name="Ян",
        status=Status.DONE,
    )
    await close_at_deadline(app, clock)
    snapshot = repo.get_snapshot(sid)
    assert snapshot is not None
    ok, missing = preserve_check(snapshot)
    assert ok is True, missing
    assert missing == []
    payload = final_rows(repo, sid)[0]["payload"]
    source_lines = {ln.strip() for ln in payload["source_text"].splitlines()}
    for line in PROTOCOL.splitlines():
        if line.strip():
            assert line.strip() in source_lines, f"строка протокола потеряна: {line!r}"


async def test_e09_send_failure_keeps_pending_then_retry_delivers(tmp_path):
    """Сбой отправки: outbox остаётся pending, state=closed, без падения; потом доставлено."""
    flaky = FlakyApi({"sendMessage": 2})  # первые два вызова sendMessage падают
    app, repo, clock, api, sid, blocks = await seed(tmp_path, api=flaky)
    add_question(
        repo,
        sid,
        blocks,
        NEEDLES[0],
        at=clock.now(),
        assignee_id=5001,
        assignee_name="Ян",
        status=Status.DONE,
    )
    clock.set(TUE_END)
    await app.handle_scheduled(clock.now())
    rows = final_rows(repo, sid)
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert rows[0]["attempts"] >= 1
    session = repo.get_session(sid)
    assert session.state is SessionState.CLOSED
    assert session.closed_at is not None
    # сбой закончился -> повторная доставка
    flaky._remaining["sendMessage"] = 0
    clock.advance(minutes=5)
    await app.handle_scheduled(clock.now())
    rows = final_rows(repo, sid)
    assert rows[0]["status"] == "sent"
    assert rows[0]["tg_message_id"] is not None
    assert len(api.messages(CHAT, "sendMessage")) == 1


async def test_e10_restart_during_publication_delivers_exactly_once(tmp_path):
    """Перезапуск во время публикации: недоставленный outbox доставлен новым App ровно раз."""
    flaky = FlakyApi({"sendMessage": 2})
    app, repo, clock, api, sid, blocks = await seed(tmp_path, api=flaky)
    clock.set(TUE_END)
    await app.handle_scheduled(clock.now())
    rows = final_rows(repo, sid)
    assert len(rows) == 1 and rows[0]["status"] == "pending"

    # перезапуск: новый App на той же БД, чистый FakeApi
    app2, repo2, clock2, api2 = make_app(tmp_path, msk(2026, 1, 13, 21, 35))
    await app2.handle_scheduled(clock2.now())
    rows = final_rows(repo2, sid)
    assert len(rows) == 1, "final_protocol должен быть один"
    assert rows[0]["status"] == "sent"
    assert rows[0]["tg_message_id"] is not None
    assert len(api2.messages(CHAT, "sendMessage")) == 1, "ровно одна доставка сводки"


async def test_e11_old_session_purged_after_new_cycle(tmp_path):
    """После публикации и старта нового цикла старая сессия удалена целиком."""
    app, repo, clock, api, sid, blocks = await seed(tmp_path)
    for needle, (uid, name) in zip(NEEDLES, ASSIGNEES, strict=False):
        qid = add_question(
            repo, sid, blocks, needle, at=clock.now(), assignee_id=uid, assignee_name=name
        )
        repo.update_question(qid, status=Status.DONE, answered_at=clock.now())
    await close_at_deadline(app, clock)
    assert repo.get_session(sid).published_at is not None
    # новый цикл: вт 22:00
    clock.set(msk(2026, 1, 13, 22, 0))
    await app.handle_scheduled(clock.now())
    assert repo.active_session().id > sid
    assert db_count(repo, "questions", sid) == 0
    assert db_count(repo, "snapshots", sid) == 0
    assert db_count(repo, "outbox", sid) == 0
    assert db_count(repo, "protocol_messages", sid) == 0
    assert repo.get_session(sid) is None


async def test_e12_published_to_target_thread(tmp_path):
    """Публикация идёт в целевой топик: message_thread_id == 55."""
    app, repo, clock, api, sid, blocks = await seed(tmp_path)
    add_question(
        repo,
        sid,
        blocks,
        NEEDLES[0],
        at=clock.now(),
        assignee_id=5001,
        assignee_name="Ян",
        status=Status.DONE,
    )
    await close_at_deadline(app, clock)
    msgs = api.messages(CHAT, "sendMessage")
    assert msgs
    assert msgs[-1].payload["message_thread_id"] == THREAD


async def test_e13_no_protocol_closed_no_protocol_zero_questions(tmp_path):
    """Протокола нет вообще: NO_PROTOCOL_TEXT, state=closed_no_protocol, вопросов ноль."""
    app, repo, clock, api, sid, blocks = await seed(
        tmp_path, protocol_text=None, state=SessionState.AWAITING_PROTOCOL
    )
    await close_at_deadline(app, clock)
    session = repo.get_session(sid)
    assert session.state is SessionState.CLOSED_NO_PROTOCOL
    assert session.closed_at is not None
    assert repo.list_questions(sid) == []
    assert repo.get_snapshot(sid) is not None  # снимок (пустой) фиксируется один раз
    notices = [o for o in repo.outbox_by_session(sid) if o["kind"] == "notice"]
    assert len(notices) == 1 and notices[0]["status"] == "sent"
    assert "Протокол собрания не поступил" in notices[0]["payload"]["text"]


async def test_e14_api_fail_should_break_direct_send_document(tmp_path):
    """Контракт fake_env: api.fail() ломает и прямые вызовы sendDocument."""
    api = FakeApi()
    api.fail("sendDocument", TelegramError(500, "x"))
    with pytest.raises(TelegramError):
        await api.send_document(CHAT, b"content", filename="f.txt")
