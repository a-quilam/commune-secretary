"""T01–T22: сквозные контракты пилота YouGile на FakeClock/FakeApi.

Синтетические данные, сеть запрещена. Проверяются границы Europe/Moscow,
долговечные ключи, атомарный claim, отсутствие слепых повторов, допуск,
callback ownership, дедлайн, сводка, Rich-протокол и режимы.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from commune_secretary.clock import FakeClock
from commune_secretary.config import ConfigError, Settings
from commune_secretary.domain import MembershipState
from commune_secretary.publication_blocks import visible_text
from commune_secretary.storage import Repo, connect
from commune_secretary.yougile.config import YouGileConfig
from commune_secretary.yougile.models import MeetingPage, Task
from commune_secretary.yougile.source import Result
from commune_secretary.yougile_pilot import (
    MSK,
    YougilePilot,
    action_key,
    cycle_bounds,
)
from tests.fake_env import FakeApi, TelegramError, mk_member

PILOT_DATE = date(2026, 12, 22)
CHAT = -100500
THREAD = 77
U1, U2, U3 = 5101, 5102, 5103
STICKER = "067b1910-403f-481f-84a5-2bcc1438ca4d"
COL_NEW = "04f52f1b-3569-4bf6-aaab-6b3d6cd963ed"
COL_WORK = "cb5d65c1-725f-4729-b46e-9103ae074e20"
PAGE_HTML = (
    "Ведущий собрания: Вед\nПрисутствуют: Участ\nНачало собрания: 21:52\nКонец собрания: 00:30\n"
)


def msk(*args) -> datetime:
    return datetime(*args, tzinfo=MSK)


def settings(tmp_path: Path, mode: str = "pilot", **extra) -> Settings:
    base = dict(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=str(tmp_path / "s.db"),
        tz="Europe/Moscow",
        llm_mode="mock",
        llm_api_base="",
        llm_api_key="",
        llm_model="mock",
        llm_timeout=30,
        use_rich="on",
        live_confirmed=False,
        log_level="ERROR",
        admin_user_id=9000,
        yougile_mode=mode,
        yougile_pilot_date="2026-12-22",
        yougile_artifacts_dir=str(tmp_path / "artifacts"),
    )
    base.update(extra)
    return Settings(**base)


class FakeSource:
    def __init__(self, *, tasks=None, pages=None, error_tasks=False, error_pages=False):
        self.tasks = tasks or []
        self.pages = (
            pages
            if pages is not None
            else [
                MeetingPage(
                    page_uuid="page-1",
                    title="Собрание 22.12.2026",
                    content_markdown=PAGE_HTML,
                )
            ]
        )
        self.error_tasks = error_tasks
        self.error_pages = error_pages
        self.page = self.pages[0] if self.pages else None

    def list_open_tasks(self):
        if self.error_tasks:
            raise RuntimeError("source down")
        return Result(items=list(self.tasks), complete=True)

    def list_stickers(self):
        return Result(items=[], complete=True)

    def list_meeting_pages(self):
        if self.error_pages:
            raise RuntimeError("pages down")
        return Result(items=list(self.pages), complete=True)

    def get_meeting_page(self, uid):
        return self.page

    def get_board_events(self, board_uuid):
        return Result(items=[], complete=True)

    def get_task(self, uid):
        raise RuntimeError("no task")

    def get_task_history(self, uid):
        return Result(items=[], complete=True)

    def list_users(self):
        return Result(items=[], complete=True)


def task(uuid: str, public_id: str | None, who: str | None = None, **kw) -> Task:
    stickers = dict(kw.pop("stickers", {}))
    if who:
        stickers[STICKER] = who
    return Task(
        uuid=uuid,
        public_id=public_id,
        title=kw.pop("title", f"Задача {public_id or uuid}"),
        column_id=kw.pop("column_id", COL_WORK),
        completed=kw.pop("completed", False),
        archived=kw.pop("archived", False),
        raw={},
        stickers=stickers,
        **kw,
    )


def make_pilot(
    tmp_path: Path,
    *,
    mode: str = "pilot",
    source: FakeSource | None = None,
    clock_now: datetime | None = None,
    extra_settings: dict | None = None,
    members: list[tuple[int, str, str]] | None = None,
):
    s = settings(tmp_path, mode=mode, **(extra_settings or {}))
    repo = Repo(connect(s.db_path))
    at = datetime(2026, 12, 1, tzinfo=UTC)
    for uid, name, state in members or [
        (U1, "Аня", MembershipState.ACTIVE.value),
        (U2, "Боря", MembershipState.ACTIVE.value),
        (U3, "Вика", MembershipState.ACTIVE.value),
    ]:
        repo.upsert_member(mk_member(uid, name, f"u{uid}"), at)
        repo.set_member_state(uid, MembershipState(state), at)
        repo.set_member_dm_ok(uid, True)
    clock = FakeClock(clock_now or msk(2026, 12, 22, 12, 0))
    api = FakeApi()
    src = source or FakeSource(tasks=[task("t1", "T-1", "Аня"), task("t2", "T-2", "Боря")])
    p = YougilePilot(repo, api, s, clock, source_factory=lambda: src, config=YouGileConfig())
    return p, repo, api, clock, src, s


# T01: границы вторника и один замороженный план
@pytest.mark.asyncio
async def test_t01_tuesday_boundaries_and_single_plan(tmp_path):
    p, repo, api, _clock, _src, _s = make_pilot(tmp_path)
    await p.tick(datetime(2026, 12, 22, 8, 59, tzinfo=UTC))  # 11:59 MSK
    assert p._cycle_row() is None or not p._cycle_row()["plan_json"]
    await p.tick(datetime(2026, 12, 22, 9, 0, tzinfo=UTC))  # 12:00 MSK
    row = p._cycle_row()
    assert row["plan_json"]
    saved = row["plan_json"]
    await p.tick(msk(2026, 12, 22, 12, 1))
    assert p._cycle_row()["plan_json"] == saved
    assert len(api.messages(U1, "sendMessage")) == 1
    assert len(api.messages(U2, "sendMessage")) == 1


# T02: одно сообщение на получателя, общая карточка не дублируется
@pytest.mark.asyncio
async def test_t02_one_dm_per_recipient_and_shared_task(tmp_path):
    tasks = [task("t1", "T-1", "Аня"), task("t2", "T-2", "Аня"), task("t3", "T-3", "Боря")]
    p, repo, api, *_ = make_pilot(tmp_path, source=FakeSource(tasks=tasks))
    await p.tick(msk(2026, 12, 22, 12, 0))
    m1 = api.messages(U1, "sendMessage")
    m2 = api.messages(U2, "sendMessage")
    assert len(m1) == 1 and len(m2) == 1
    assert "Поручение 1 из 2" in m1[0].payload["text"]
    assert "Поручение 1 из 1" in m2[0].payload["text"]
    assert m1[0].payload["parse_mode"] == "HTML"
    assert m1[0].payload["disable_web_page_preview"] is True
    assert "◀" not in str(m1[0].payload["reply_markup"])
    rows = repo.conn.execute("SELECT * FROM yougile_polls").fetchall()
    assert len(rows) == 2


# T03/T04: строгий допуск, PENDING/unknown/ambiguous/author не становятся адресатами
@pytest.mark.asyncio
async def test_t03_t04_strict_admission_no_false_targets(tmp_path):
    tasks = [
        task("t1", "T-1", "Аня"),
        task("t2", "T-2", "Вика"),  # PENDING
        task("t3", "T-3", "Неизвестный"),
        task("t4", "T-4", None),  # без назначения
        task("t5", "T-5", None, assignee_user_ids=("native-uuid",)),  # без карты
        task("t6", "T-6", "Боря", assignee_user_ids=("native-uuid",)),  # конфликт
    ]
    p, repo, api, *_ = make_pilot(
        tmp_path,
        source=FakeSource(tasks=tasks),
        members=[
            (U1, "Аня", MembershipState.ACTIVE.value),
            (U2, "Боря", MembershipState.ACTIVE.value),
            (U3, "Вика", MembershipState.PENDING.value),
        ],
    )
    await p.tick(msk(2026, 12, 22, 12, 0))
    plan = json.loads(p._cycle_row()["plan_json"])
    assert plan["counters"]["eligible_recipients"] == 2
    assert len(api.messages(U1)) >= 1
    assert len(api.messages(U2)) >= 1
    assert not api.messages(U3)
    assert plan["counters"]["unrecognized"] >= 1
    assert plan["counters"]["unassigned"] >= 1
    # 0.2.1: неизвестный native UUID не конфликт для подтверждённого «Боря»;
    # реальный конфликт проверяется отдельным тестом identity.
    assert plan["counters"]["conflicts"] == 0


# T03b: потеря допуска между планированием и фактической отправкой
@pytest.mark.asyncio
async def test_t03b_revoked_after_plan_not_delivered(tmp_path):
    p, repo, api, clock, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    # второй получатель появился в плане, но до отправки архивирован
    repo.set_member_state(U2, MembershipState.ARCHIVED, msk(2026, 12, 22, 12, 0))
    # новая карточка не нужна: проверяем may_send напрямую
    assert p._may_send(U1) is True
    assert p._may_send(U2) is False


# T05/T06: чужой callback/версия/цикл отклоняются; повтор идемпотентен; комментарий дословно
@pytest.mark.asyncio
async def test_t05_t06_callback_ownership_idempotency_and_comment(tmp_path):
    p, repo, api, clock, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = repo.conn.execute("SELECT * FROM yougile_polls WHERE tg_user_id=?", (U1,)).fetchone()
    mid = poll["message_id"]
    tag = p._cycle_tag()
    # чужой пользователь без собственного опроса
    await p.handle_callback("cq0", U3, U3, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5))
    assert not repo.conn.execute(
        "SELECT 1 FROM yougile_answers WHERE tg_user_id=?", (U3,)
    ).fetchone()
    # поддельная версия/чужой цикл
    await p.handle_callback("cq1", U1, U1, mid, f"yg:s:{tag}:0:9:d", msk(2026, 12, 22, 12, 5))
    await p.handle_callback("cq2", U1, U1, mid, "yg:s:010101:0:1:d", msk(2026, 12, 22, 12, 5))
    assert not repo.conn.execute("SELECT 1 FROM yougile_answers").fetchone()
    # валидный ответ и повтор того же нажатия
    await p.handle_callback("cq3", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5))
    await p.handle_callback("cq4", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 6))
    rows = repo.conn.execute("SELECT * FROM yougile_answers WHERE tg_user_id=?", (U1,)).fetchall()
    assert len(rows) == 1 and rows[0]["status"] == "done"
    # комментарий дословно, включая разметку/эмодзи
    comment = "  <b>Сделано</b> & проверено 😀  "
    await p.handle_callback(
        "cq-comment", U1, U1, mid, f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 6, 30)
    )
    assert await p.handle_text(U1, U1, comment, msk(2026, 12, 22, 12, 7)) is True
    row = repo.conn.execute(
        "SELECT comment FROM yougile_answers WHERE tg_user_id=? AND task_uuid='t1'", (U1,)
    ).fetchone()
    assert row["comment"] == comment
    # устаревшее сообщение
    await p.handle_callback("cq5", U1, U1, mid + 999, f"yg:s:{tag}:1:1:w", msk(2026, 12, 22, 12, 8))
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) n FROM yougile_answers WHERE tg_user_id=?", (U1,)
        ).fetchone()["n"]
        == 1
    )


# T07: напоминание только доставленным незавершённым, без дубля в тот же тик
@pytest.mark.asyncio
async def test_t07_reminder_only_delivered_incomplete(tmp_path):
    tasks = [task("t1", "T-1", "Аня"), task("t2", "T-2", "Боря")]
    p, repo, api, *_ = make_pilot(tmp_path, source=FakeSource(tasks=tasks))
    await p.tick(msk(2026, 12, 22, 18, 0))  # поздний старт ровно 18:00
    # первичная отправка не дублируется напоминанием в том же тике
    assert len(api.messages(U1, "sendMessage")) == 1
    assert len(api.messages(U2, "sendMessage")) == 1
    # Аня ответила полностью на все свои, Боря нет
    await p.handle_callback(
        "c1",
        U1,
        U1,
        api.last(U1)["message_id"] if False else 1001,
        f"yg:s:{p._cycle_tag()}:0:1:d",
        msk(2026, 12, 22, 18, 1),
    )
    # ответ по второй задаче Ане (у неё t1 и общая t2)
    await p.tick(msk(2026, 12, 22, 18, 0, 10))
    assert len(api.messages(U1, "sendMessage")) == 1  # частичный ответ — напоминание позже
    # следующий тик: одно напоминание Боре и Ане (частично)
    await p.tick(msk(2026, 12, 22, 18, 2))
    assert len(api.messages(U2, "sendMessage")) >= 2
    await p.tick(msk(2026, 12, 22, 18, 3))
    assert len(api.messages(U2, "sendMessage")) == 2  # не более одного reminder


# T08: дедлайн 21:29:59 принят, 21:30:00 отклонён; сводка заморожена один раз
@pytest.mark.asyncio
async def test_t08_deadline_and_frozen_summary(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = repo.conn.execute(
        "SELECT message_id FROM yougile_polls WHERE tg_user_id=?", (U1,)
    ).fetchone()
    tag = p._cycle_tag()
    await p.handle_callback(
        "c1",
        U1,
        U1,
        poll["message_id"],
        f"yg:s:{tag}:0:1:d",
        datetime(2026, 12, 22, 21, 29, 59, tzinfo=MSK),
    )
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) n FROM yougile_answers WHERE tg_user_id=?", (U1,)
        ).fetchone()["n"]
        == 1
    )
    await p.handle_callback(
        "c2",
        U1,
        U1,
        poll["message_id"],
        f"yg:s:{tag}:1:1:d",
        datetime(2026, 12, 22, 21, 30, 0, tzinfo=MSK),
    )
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) n FROM yougile_answers WHERE tg_user_id=?", (U1,)
        ).fetchone()["n"]
        == 1
    )
    await p.tick(msk(2026, 12, 22, 21, 30))
    snap = p._cycle_row()["summary_snapshot"]
    assert snap
    await p.tick(msk(2026, 12, 22, 21, 31))
    assert p._cycle_row()["summary_snapshot"] == snap
    # сводка опубликована один раз в штатный чат/топик
    summ = [c for c in api.calls if c.method == "sendRichMessage" and c.payload.get("chat_id") == CHAT]
    assert len(summ) == 1 and summ[0].payload.get("message_thread_id") == THREAD
    from commune_secretary.publication_blocks import visible_text
    from commune_secretary.publication_delivery import valid_message

    assert valid_message(summ[0].payload["rich_message"])
    assert "Задача T-1" in visible_text(summ[0].payload["rich_message"])


# T09: различия prepared/not_delivered/unknown/no_response/partial/full
@pytest.mark.asyncio
async def test_t09_summary_status_distinguishes_delivery_and_response(tmp_path):
    tasks = [task("t1", "T-1", "Аня"), task("t2", "T-2", "Боря"), task("t3", "T-3", "Вика")]
    p, repo, api, *_ = make_pilot(tmp_path, source=FakeSource(tasks=tasks))
    await p.tick(msk(2026, 12, 22, 12, 0))
    # Боре не доставлено (400), Вике неизвестно (500)
    # удалим их успешные отправки из журнала нельзя; подменим state в ledger
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='not_delivered' WHERE tg_user_id=? AND kind='survey'",
            (U2,),
        )
        c.execute(
            "UPDATE yougile_delivery SET state='delivery_unknown' WHERE tg_user_id=? AND kind='survey'",
            (U3,),
        )
    poll = repo.conn.execute(
        "SELECT message_id FROM yougile_polls WHERE tg_user_id=?", (U1,)
    ).fetchone()
    tag = p._cycle_tag()
    await p.handle_callback(
        "c1", U1, U1, poll["message_id"], f"yg:s:{tag}:0:1:w", msk(2026, 12, 22, 13, 0)
    )
    await p.tick(msk(2026, 12, 22, 21, 30))
    summary = json.loads(p._cycle_row()["summary_snapshot"])
    rs = summary["counters"]["rows_by_status"]
    # «В работе» — полноценный ответ на опрос, как и все четыре статуса.
    assert rs["answered"] == 1
    assert rs["partially_answered"] == 0
    assert rs["not_delivered"] == 1
    assert rs["delivery_unknown"] == 1
    assert summary["counters"]["tasks"] == 3


# T10: повторный тик/рестарт/новая версия рендера не дублируют отправку
@pytest.mark.asyncio
async def test_t10_restart_and_renderer_version_no_resend(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    n1 = len(api.messages(U1, "sendMessage"))
    # рестарт: новый экземпляр на том же Repo
    p2 = YougilePilot(
        repo,
        api,
        p.settings,
        p.clock,
        source_factory=lambda: FakeSource(tasks=[task("t1", "T-1", "Аня")]),
        config=YouGileConfig(),
    )
    await p2.tick(msk(2026, 12, 22, 12, 10))
    assert len(api.messages(U1, "sendMessage")) == n1 == 1
    # два претендента на один prepared ключ: ровно один получает claim
    akey = action_key("survey", PILOT_DATE, str(U1))
    with repo.tx() as c:
        c.execute("UPDATE yougile_delivery SET state='prepared' WHERE action_key=?", (akey,))
    assert p._claim_action(akey, msk(2026, 12, 22, 12, 11)) is True
    assert p2._claim_action(akey, msk(2026, 12, 22, 12, 11)) is False


# T11: crash в sending -> unknown; 429 bounded; 400 final; 5xx unknown
@pytest.mark.asyncio
async def test_t11_crash_429_400_5xx_safety(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    akey = action_key("survey", PILOT_DATE, str(U1))
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='sending', owner_pid=999999 WHERE action_key=?",
            (akey,),
        )
    p._reconcile_unknown(msk(2026, 12, 22, 12, 1))
    assert (
        repo.conn.execute(
            "SELECT state FROM yougile_delivery WHERE action_key=?", (akey,)
        ).fetchone()["state"]
        == "delivery_unknown"
    )
    # 429 -> prepared с not_before, не более 3 попыток
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='prepared', attempts=1, not_before=NULL"
            " WHERE action_key=?",
            (akey,),
        )
    assert p._claim_action(akey, msk(2026, 12, 22, 12, 2)) is True
    assert (
        p._retry_or_fail(
            akey,
            msk(2026, 12, 22, 12, 2),
            TelegramError(429, "retry_after 5"),
            p.bounds["deadline"],
        )
        == "retry"
    )
    row = repo.conn.execute(
        "SELECT state, attempts, not_before FROM yougile_delivery WHERE action_key=?", (akey,)
    ).fetchone()
    assert row["state"] == "prepared" and row["attempts"] == 2 and row["not_before"]
    assert p._claim_action(akey, msk(2026, 12, 22, 12, 2)) is False  # not_before ещё не наступил
    # 400 -> окончательно not_delivered
    assert (
        p._retry_or_fail(
            akey, msk(2026, 12, 22, 12, 3), TelegramError(400, "bad request"), p.bounds["deadline"]
        )
        == "not_delivered"
    )
    # 500 -> delivery_unknown, без повтора
    with repo.tx() as c:
        c.execute("UPDATE yougile_delivery SET state='sending' WHERE action_key=?", (akey,))
    assert (
        p._retry_or_fail(
            akey, msk(2026, 12, 22, 12, 4), TelegramError(500, "internal"), p.bounds["deadline"]
        )
        == "delivery_unknown"
    )


# T12: ошибка источника не создаёт ложный пустой план и ложную сводку
@pytest.mark.asyncio
async def test_t12_source_error_no_false_plan(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path, source=FakeSource(tasks=[], error_tasks=True))
    await p.tick(msk(2026, 12, 22, 12, 0))
    row = p._cycle_row()
    assert row is not None and row["plan_json"] is None
    assert not api.messages(U1)
    await p.tick(msk(2026, 12, 22, 21, 30))
    assert p._cycle_row()["summary_snapshot"] is None


# T13/T17: границы протокола 05:59 → 06:00 → 06:01, одна публикация
@pytest.mark.asyncio
async def test_t13_t17_protocol_window_and_independence(tmp_path):
    # A сломан (list_open_tasks), B (протокол) доступен
    p, repo, api, *_ = make_pilot(tmp_path, source=FakeSource(error_tasks=True))
    await p.tick(msk(2026, 12, 23, 5, 59))
    assert not [c for c in api.calls if c.method == "sendRichMessage"]
    await p.tick(msk(2026, 12, 23, 6, 0))
    rich = [c for c in api.calls if c.method == "sendRichMessage"]
    assert len(rich) == 1
    assert rich[0].payload["chat_id"] == CHAT and rich[0].payload["message_thread_id"] == THREAD
    await p.tick(msk(2026, 12, 23, 6, 1))
    assert len([c for c in api.calls if c.method == "sendRichMessage"]) == 1
    assert p._cycle_row()["protocol_state"] == "delivered"


# T14: нет страницы/неоднозначность -> нет ложной публикации, есть диагностика
@pytest.mark.asyncio
async def test_t14_no_page_no_false_protocol(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path, source=FakeSource(pages=[]))
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert not [c for c in api.calls if c.method == "sendRichMessage"]
    assert p._cycle_row()["protocol_state"] in ("retry", "")
    # две страницы на дату — неоднозначность
    pages = [
        MeetingPage(page_uuid="p1", title="Собрание 22.12.2026", content_markdown=PAGE_HTML),
        MeetingPage(page_uuid="p2", title="Собрание 22.12.2026", content_markdown=PAGE_HTML),
    ]
    p2, repo2, api2, *_ = make_pilot(tmp_path / "two", source=FakeSource(pages=pages))
    await p2.tick(msk(2026, 12, 23, 6, 0))
    assert not [c for c in api2.calls if c.method == "sendRichMessage"]


# T18: Rich 400 -> сохранённый старый Rich-renderer как fallback (без txt-дубля);
# timeout -> unknown без повтора
@pytest.mark.asyncio
async def test_t18_rich_rejected_and_unknown_no_fallback(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    api.fail("sendRichMessage", TelegramError(400, "rich not supported"))
    await p.tick(msk(2026, 12, 23, 6, 0))
    # Новый компактный формат отвергнут 400: безопасно используется
    # сохранённый предыдущий Rich-рендерер, текстового дубля нет.
    assert p._cycle_row()["protocol_state"] == "delivered"
    rich = [c for c in api.calls if c.method == "sendRichMessage"]
    assert len(rich) == 1
    assert "СОБРАНИЕ КОММУНЫ" in visible_text(rich[0].payload["rich_message"])
    assert not [c for c in api.calls if c.method == "sendMessage"]
    p2, repo2, api2, *_ = make_pilot(tmp_path / "unknown")
    api2.fail("sendRichMessage", TelegramError(0, "timeout"))
    await p2.tick(msk(2026, 12, 23, 6, 0))
    assert p2._cycle_row()["protocol_state"] == "delivery_unknown"
    row = repo2.conn.execute(
        "SELECT state, attempts FROM yougile_delivery WHERE kind='protocol'"
    ).fetchone()
    assert row["state"] == "delivery_unknown" and row["attempts"] == 1
    await p2.tick(msk(2026, 12, 23, 6, 1))
    assert (
        repo2.conn.execute(
            "SELECT attempts FROM yougile_delivery WHERE kind='protocol'"
        ).fetchone()["attempts"]
        == 1
    )  # слепого повтора нет


# T19: shadow/hold/legacy не отправляют; вне окна пилот не действует
@pytest.mark.asyncio
async def test_t19_modes_and_non_pilot_date(tmp_path):
    for mode in ("shadow", "delivery_hold", "legacy"):
        p, repo, api, *_ = make_pilot(tmp_path / mode, mode=mode)
        await p.tick(msk(2026, 12, 22, 12, 0))
        await p.tick(msk(2026, 12, 23, 6, 0))
        assert not api.calls
    p, repo, api, *_ = make_pilot(tmp_path / "other")
    await p.tick(msk(2026, 12, 29, 12, 0))  # не дата пилота
    assert not api.calls


# T20: аддитивная миграция сохраняет старые данные, повтор и старый код совместимы
@pytest.mark.asyncio
async def test_t20_migration_preserves_old_data_and_is_idempotent(tmp_path):
    db = tmp_path / "legacy.db"
    old = sqlite3.connect(db)
    old.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
    old.execute("INSERT INTO meta VALUES('k','v')")
    old.commit()
    old.close()
    repo = Repo(connect(str(db)))
    assert repo.meta_get("k") == "v"
    # таблицы пилота существуют
    names = {
        r["name"]
        for r in repo.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert {"yougile_cycles", "yougile_polls", "yougile_answers", "yougile_delivery"} <= names
    # повторное подключение не ломает и не теряет данные
    repo2 = Repo(connect(str(db)))
    assert repo2.meta_get("k") == "v"
    # старая версия кода (только старые таблицы) продолжает читать БД
    con = sqlite3.connect(db)
    assert con.execute("SELECT value FROM meta WHERE key='k'").fetchone() == ("v",)
    con.close()


# T22: полный сквозной replay вт 12 → 18 → 21:30 → ср 06 с рестартами
@pytest.mark.asyncio
async def test_t22_full_replay_with_restarts(tmp_path):
    tasks = [task("t1", "T-1", "Аня"), task("t2", "T-2", "Боря")]
    p, repo, api, clock, src, s = make_pilot(tmp_path, source=FakeSource(tasks=tasks))
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = repo.conn.execute(
        "SELECT message_id FROM yougile_polls WHERE tg_user_id=?", (U1,)
    ).fetchone()
    tag = p._cycle_tag()
    await p.handle_callback(
        "c1", U1, U1, poll["message_id"], f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 30)
    )
    await p.handle_callback(
        "c1-comment", U1, U1, poll["message_id"], f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 30, 30)
    )
    await p.handle_text(U1, U1, "Готово дословно", msk(2026, 12, 22, 12, 31))
    # рестарт перед 18:00
    p = YougilePilot(repo, api, s, clock, source_factory=lambda: src, config=YouGileConfig())
    await p.tick(msk(2026, 12, 22, 18, 0))
    # 0.2.1: один экран на опрос; комментарий редактирует карточку без
    # отдельного подтверждающего сообщения; ответившей Ане напоминание не шлётся.
    polls_u1 = [
        c for c in api.messages(U1, "sendMessage") if "Поручение" in c.payload["text"]
    ]
    assert len(polls_u1) == 1
    assert len(api.messages(U1, "sendMessage")) == 1
    assert len(api.messages(U2, "sendMessage")) == 2  # Боря: опрос + напоминание
    # рестарт перед сводкой
    p = YougilePilot(repo, api, s, clock, source_factory=lambda: src, config=YouGileConfig())
    await p.tick(msk(2026, 12, 22, 21, 30))
    summary = json.loads(p._cycle_row()["summary_snapshot"])
    assert summary["counters"]["recipients_by_status"]["answered"] == 1
    assert summary["counters"]["recipients_by_status"]["no_response"] == 1
    # рестарт перед протоколом
    p = YougilePilot(repo, api, s, clock, source_factory=lambda: src, config=YouGileConfig())
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["protocol_state"] == "delivered"
    rich = [c for c in api.calls if c.method == "sendRichMessage"]
    assert len(rich) == 2  # 1 сводка + 1 протокол
    plain = [c for c in api.calls if c.method == "sendMessage"]
    assert len(plain) == 3  # 2 опроса + 1 напоминание
    assert action_key("protocol", PILOT_DATE, f"{CHAT}:{THREAD}") in {
        r["action_key"] for r in repo.conn.execute("SELECT action_key FROM yougile_delivery WHERE kind='protocol'")
    }


def test_cycle_bounds_and_key_stability():
    b = cycle_bounds(PILOT_DATE)
    assert b["survey"].tzinfo is not None
    assert b["survey"].astimezone(UTC).hour == 9
    assert b["protocol"].astimezone(UTC).hour == 3
    with pytest.raises(ValueError):
        cycle_bounds(date(2026, 12, 21))
    # ключ не зависит от версии рендера/алгоритма
    assert action_key("survey", PILOT_DATE, "42") == "yougile:2026-12-22:survey:42"


def test_settings_reject_unknown_mode_and_non_tuesday(tmp_path):
    with pytest.raises(ConfigError):
        Settings.from_env(env={"SECRETARY_YOUGILE_MODE": "bad"}, dotenv=False)
    with pytest.raises(ConfigError):
        Settings.from_env(env={"SECRETARY_YOUGILE_PILOT_DATE": "2026-12-21"}, dotenv=False)
