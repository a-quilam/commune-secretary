"""Регрессия находок независимой ревизии G4 (Codex, 19.12.2026).

Каждый тест воспроизводит конкретный дефект из отчёта G4 и фиксирует
безопасное поведение. Синтетика, FakeClock/FakeApi, без сети.
"""

from __future__ import annotations

import json

import pytest

from commune_secretary.domain import MembershipState
from commune_secretary.meeting.header import parse_header
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.readable import html_to_readable
from commune_secretary.meeting.rendering import build_rich_message
from commune_secretary.surveys.identity import IdentityResolver
from commune_secretary.surveys.models import AnswerState, Response
from commune_secretary.surveys.planning import SurveyPlanner
from commune_secretary.surveys.summary import SummaryBuilder
from commune_secretary.yougile.models import MeetingPage
from commune_secretary.yougile_pilot import action_key
from tests.fake_env import TelegramError
from tests.test_s_release import make_app
from tests.test_yougile_pilot import (
    U1,
    U2,
    FakeSource,
    make_pilot,
    msk,
    task,
)


def _poll(repo, tid=U1):
    return repo.conn.execute("SELECT * FROM yougile_polls WHERE tg_user_id=?", (tid,)).fetchone()


def _answer_cb(p, repo, tid, idx=0, code="d", when=None):
    poll = _poll(repo, tid)
    return p.handle_callback(
        f"cq-{tid}-{idx}-{code}",
        tid,
        tid,
        int(poll["message_id"]),
        f"yg:s:{p._cycle_tag()}:{idx}:1:{code}",
        when or msk(2026, 12, 22, 12, 5),
    )


# G4-01: shadow не публикует готовый protocol payload
@pytest.mark.asyncio
async def test_g4_01_shadow_never_sends_protocol(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_cycles SET protocol_rich_json=?, protocol_state='ready'"
            " WHERE cycle_date=?",
            ('{"blocks": []}', p.cycle_date_str()),
        )
    p.mode = "shadow"
    await p._run_protocol(msk(2026, 12, 23, 6, 0))
    await p._send_protocol(msk(2026, 12, 23, 6, 0))
    assert not [c for c in api.calls if c.method == "sendRichMessage"]
    assert p._cycle_row()["protocol_state"] == "ready"


# G4-02: 500 -> unknown; последующий tick/отзыв допуска не перезаписывает unknown
@pytest.mark.asyncio
async def test_g4_02_unknown_poll_not_overwritten_by_later_tick(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    api.fail("sendMessage", TelegramError(500, "boom"))
    await p.tick(msk(2026, 12, 22, 12, 0))
    assert _poll(repo, U1)["state"] == "delivery_unknown"
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='delivery_unknown' WHERE action_key=?",
            (action_key("survey", p.pilot_date, str(U1)),),
        )
    before = len(api.messages(U1, "sendMessage"))
    repo.set_member_state(U1, MembershipState.PENDING, msk(2026, 12, 22, 12, 1))
    await p.tick(msk(2026, 12, 22, 12, 1))
    assert _poll(repo, U1)["state"] == "delivery_unknown"
    row = repo.conn.execute(
        "SELECT state FROM yougile_delivery WHERE action_key=?",
        (action_key("survey", p.pilot_date, str(U1)),),
    ).fetchone()
    assert row["state"] == "delivery_unknown"
    assert len(api.messages(U1, "sendMessage")) == before


# G4-03: исчерпание 429 попыток финализирует и ledger, и poll
@pytest.mark.asyncio
async def test_g4_03_429_exhausted_marks_ledger_not_delivered(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    akey = action_key("survey", p.pilot_date, str(U1))
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='prepared', attempts=2 WHERE action_key=?",
            (akey,),
        )
        c.execute("UPDATE yougile_polls SET state='prepared' WHERE tg_user_id=?", (U1,))
    assert p._claim_action(akey, msk(2026, 12, 22, 12, 2)) is True
    outcome = p._retry_or_fail(
        akey,
        msk(2026, 12, 22, 12, 2),
        TelegramError(429, "retry_after 5"),
        p.bounds["deadline"],
    )
    assert outcome == "not_delivered"
    assert (
        repo.conn.execute(
            "SELECT state FROM yougile_delivery WHERE action_key=?", (akey,)
        ).fetchone()["state"]
        == "not_delivered"
    )
    assert _poll(repo, U1)["state"] == "not_delivered"


# G4-04: пересечение дедлайна между отправками останавливает следующую
@pytest.mark.asyncio
async def test_g4_04_deadline_crossed_mid_send_stops_next_recipient(tmp_path):
    p, repo, api, clock, *_ = make_pilot(tmp_path, clock_now=msk(2026, 12, 22, 21, 29, 59))
    orig = api.send_message

    async def slow_send(chat_id, text, **kw):
        msg = await orig(chat_id, text, **kw)
        clock.set(msk(2026, 12, 22, 21, 30, 1))
        return msg

    api.send_message = slow_send
    await p.tick(msk(2026, 12, 22, 21, 29, 59))
    total = len(api.messages(U1, "sendMessage")) + len(api.messages(U2, "sendMessage"))
    assert total == 1
    states = {
        r["tg_user_id"]: r["state"]
        for r in repo.conn.execute("SELECT tg_user_id, state FROM yougile_polls").fetchall()
    }
    assert states[U1] == "delivered" and states[U2] == "prepared"


# G4-05: сбой pilot callback не помечает update done (остаётся pending для повтора)
@pytest.mark.asyncio
async def test_g4_05_callback_exception_leaves_update_pending(tmp_path):
    app, repo, *_ = make_app(
        tmp_path,
        yougile_mode="pilot",
        yougile_artifacts_dir=str(tmp_path / "art"),
    )
    assert app.yougile is not None

    async def boom(*a, **kw):
        raise RuntimeError("boom")

    app.yougile.handle_callback = boom
    upd = {
        "update_id": 99001,
        "callback_query": {
            "id": "cb-99001",
            "from": {"id": U1},
            "data": "yg:s:221226:0:1:d",
            "message": {"message_id": 1, "chat": {"id": U1, "type": "private"}},
        },
    }
    repo.enqueue_update(99001, json.dumps(upd, ensure_ascii=False))
    await app.handle_update(upd)
    row = repo.get_update_row(99001)
    assert row["status"] == "pending" and row["attempts"] == 1


# G4-06: delivery_hold принимает комментарий, но не шлёт подтверждений
@pytest.mark.asyncio
async def test_g4_06_hold_accepts_comment_without_external_send(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await _answer_cb(p, repo, U1, idx=0)
    poll = _poll(repo, U1)
    await p.handle_callback(
        "cq-comment",
        U1,
        U1,
        int(poll["message_id"]),
        f"yg:c:{p._cycle_tag()}:0:1",
        msk(2026, 12, 22, 12, 5),
    )
    p.mode = "delivery_hold"
    before = len(api.calls)
    ok = await p.handle_text(U1, U1, "комментарий в hold", msk(2026, 12, 22, 12, 10))
    assert ok is True
    assert len(api.calls) == before
    row = repo.conn.execute(
        "SELECT comment FROM yougile_answers WHERE tg_user_id=?", (U1,)
    ).fetchone()
    assert row["comment"] == "комментарий в hold"


# G4-09: дубль-конфликт вне замороженных опросов не считается доставленным
@pytest.mark.asyncio
async def test_g4_09_summary_only_counts_frozen_poll_pairs(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    plan = json.loads(p._cycle_row()["plan_json"])
    item = dict(plan["items"][0])
    item["task_uuid"] = "dup-1"
    item["public_id"] = "DUP-1"
    item["title"] = "Дубль"
    item["assignments"] = [
        {
            **item["assignments"][0],
            "tg_user_id": U1,
            "delivery_eligible": True,
            "admitted": True,
            "excluded_reason": None,
        }
    ]
    plan["items"] = plan["items"] + [item, dict(item)]
    snap = p._build_summary(msk(2026, 12, 22, 21, 30), plan)
    dup_rows = [r for r in snap["rows"] if r["task_uuid"] == "dup-1"]
    assert len(dup_rows) == 1
    # Known raw evidence stays visible, but the pair is outside the frozen
    # ready_recipients gate, so it is not eligible/answered/delivered.
    assert dup_rows[0]["person_key"] == f"tg:{U1}"
    assert dup_rows[0]["status_code"] == "not_polled"
    assert dup_rows[0]["delivery"] == "prepared"
    assert snap["counters"]["tasks_without_address"] == 1
    assert not any(r["eligible"] and r["delivery"] == "delivered" for r in dup_rows)


# G4-10: комментарий только по явному «✏️ Комментарий», одноразово; /start и ошибка edit его снимают
@pytest.mark.asyncio
async def test_g4_10_comment_requires_explicit_focus(tmp_path):
    tasks = [task("t1", "T-1", "Аня"), task("t2", "T-2", "Аня"), task("t3", "T-3", "Боря")]
    p, repo, api, *_ = make_pilot(tmp_path, source=FakeSource(tasks=tasks))
    await p.tick(msk(2026, 12, 22, 12, 0))
    assert _poll(repo, U1)["comment_focus"] is None
    # без нажатия кнопки текст не перехватывается и не удаляется
    assert await p.handle_text(U1, U1, "привет", msk(2026, 12, 22, 12, 5)) is False
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) AS n FROM yougile_answers WHERE tg_user_id=?", (U1,)
        ).fetchone()["n"]
        == 0
    )
    # /start не сохраняется комментарием
    await _answer_cb(p, repo, U1, idx=0)
    assert _poll(repo, U1)["comment_focus"] is None
    assert await p.handle_text(U1, U1, "/start", msk(2026, 12, 22, 12, 6)) is False
    poll = _poll(repo, U1)
    await p.handle_callback(
        "cq-comment",
        U1,
        U1,
        int(poll["message_id"]),
        f"yg:c:{p._cycle_tag()}:0:1",
        msk(2026, 12, 22, 12, 6, 30),
    )
    assert _poll(repo, U1)["comment_focus"] == 0
    assert await p.handle_text(U1, U1, "сохранённый комментарий", msk(2026, 12, 22, 12, 7)) is True
    assert _poll(repo, U1)["comment_focus"] is None
    assert (
        repo.conn.execute(
            "SELECT comment FROM yougile_answers WHERE tg_user_id=?", (U1,)
        ).fetchone()["comment"]
        == "сохранённый комментарий"
    )
    # второй случайный текст больше не перетирает комментарий
    assert await p.handle_text(U1, U1, "ещё текст", msk(2026, 12, 22, 12, 8)) is False
    assert (
        repo.conn.execute(
            "SELECT comment FROM yougile_answers WHERE tg_user_id=?", (U1,)
        ).fetchone()["comment"]
        == "сохранённый комментарий"
    )
    # ошибка edit при навигации снимает ожидание комментария (неоднозначный экран)
    poll = _poll(repo, U1)
    await p.handle_callback(
        "cq-comment2",
        U1,
        U1,
        int(poll["message_id"]),
        f"yg:c:{p._cycle_tag()}:0:1",
        msk(2026, 12, 22, 12, 8, 30),
    )
    assert _poll(repo, U1)["comment_focus"] == 0
    api.fail("editMessageText", TelegramError(500, "edit failed"))
    await p.handle_callback(
        "cq-nav",
        U1,
        U1,
        int(poll["message_id"]),
        f"yg:n:{p._cycle_tag()}:1:1",
        msk(2026, 12, 22, 12, 9),
    )
    assert _poll(repo, U1)["comment_focus"] is None


# G4-11: reconcile не обрывает свежий/живой sending; recover не трогает живой PID
@pytest.mark.asyncio
async def test_g4_11_reconcile_respects_fresh_sending_and_recover_force(tmp_path):
    import os

    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    akey = action_key("survey", p.pilot_date, str(U1))
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='sending', owner_pid=999999 WHERE action_key=?",
            (akey,),
        )
        c.execute("UPDATE yougile_polls SET state='sending' WHERE tg_user_id=?", (U1,))

    def ledger():
        return repo.conn.execute(
            "SELECT state FROM yougile_delivery WHERE action_key=?", (akey,)
        ).fetchone()["state"]

    p._reconcile_unknown(msk(2026, 12, 22, 12, 1), stale_seconds=120)
    assert ledger() == "sending"
    p._reconcile_unknown(msk(2026, 12, 22, 12, 3), stale_seconds=120)
    assert ledger() == "delivery_unknown"
    assert _poll(repo, U1)["state"] == "delivery_unknown"
    # живой PID-владелец: recover не имеет права объявлять unknown
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='sending', owner_pid=? WHERE action_key=?",
            (os.getpid(), akey),
        )
        c.execute("UPDATE yougile_polls SET state='sending' WHERE tg_user_id=?", (U1,))
    p.recover(msk(2026, 12, 22, 12, 1))
    assert ledger() == "sending"
    # мёртвый PID (краш) -> recover принудительно unknown
    with repo.tx() as c:
        c.execute("UPDATE yougile_delivery SET owner_pid=999999 WHERE action_key=?", (akey,))
    p.recover(msk(2026, 12, 22, 12, 1))
    assert ledger() == "delivery_unknown"
    # отправка протокола, оборванная крашем: protocol_state тоже unknown
    pakey = action_key("protocol", p.pilot_date, "-100500:77")
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_cycles SET protocol_state='ready', protocol_rich_json='{}'"
            " WHERE cycle_date=?",
            (p.cycle_date_str(),),
        )
        c.execute(
            "INSERT OR REPLACE INTO yougile_delivery(action_key, cycle_date, kind, state,"
            " owner_pid, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
            (pakey, p.cycle_date_str(), "protocol", "sending", 999999, "x", "x"),
        )
    p.recover(msk(2026, 12, 22, 12, 1))
    assert p._cycle_row()["protocol_state"] == "delivery_unknown"


# G4-12 + G4-13: owns_scheduler только в окне; shadow создаёт durable ledger
@pytest.mark.asyncio
async def test_g4_12_13_owns_scheduler_window_and_shadow_ledger(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path, mode="shadow")
    assert p.owns_scheduler(msk(2026, 12, 21, 12, 0)) is False
    assert p.owns_scheduler(msk(2026, 12, 22, 0, 0)) is True
    assert p.owns_scheduler(msk(2026, 12, 29, 21, 59)) is True
    assert p.owns_scheduler(msk(2026, 12, 29, 22, 0)) is False
    await p.tick(msk(2026, 12, 22, 12, 0))
    rows = repo.conn.execute("SELECT state FROM yougile_delivery WHERE kind='survey'").fetchall()
    assert len(rows) == 2 and all(r["state"] == "prepared" for r in rows)
    assert not api.calls
    p.mode = "pilot"
    await p.tick(msk(2026, 12, 22, 12, 1))
    assert len(api.messages(U1, "sendMessage")) == 1
    assert len(api.messages(U2, "sendMessage")) == 1


# G4-14: can_dm строг (строка "0"/2 не считаются разрешением)
@pytest.mark.asyncio
async def test_g4_14_can_dm_is_strict(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    with repo.tx() as c:
        c.execute("UPDATE members SET can_dm='0' WHERE tg_user_id=?", (U1,))
    assert p._may_send(U1) is False
    with repo.tx() as c:
        c.execute("UPDATE members SET can_dm=2 WHERE tg_user_id=?", (U1,))
    assert p._may_send(U1) is False
    with repo.tx() as c:
        c.execute("UPDATE members SET can_dm=1 WHERE tg_user_id=?", (U1,))
    assert p._may_send(U1) is True


# G4-15: callback требует message_id, актуальную версию; навигация после дедлайна no-op
@pytest.mark.asyncio
async def test_g4_15_callback_strict_message_version_deadline(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    tag = p._cycle_tag()
    await p.handle_callback(
        "cq-no-mid", U1, U1, None, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5)
    )
    assert repo.conn.execute("SELECT COUNT(*) AS n FROM yougile_answers").fetchone()["n"] == 0
    await p.handle_callback(
        "cq-bad-ver", U1, U1, int(poll["message_id"]), f"yg:s:{tag}:0:2:d", msk(2026, 12, 22, 12, 5)
    )
    assert repo.conn.execute("SELECT COUNT(*) AS n FROM yougile_answers").fetchone()["n"] == 0
    await _answer_cb(p, repo, U1, idx=0)
    before = len(api.calls)
    await p.handle_callback(
        "cq-nav-late",
        U1,
        U1,
        int(poll["message_id"]),
        f"yg:n:{tag}:1:1",
        msk(2026, 12, 22, 21, 30, 0),
    )
    assert len(api.calls) == before + 1  # только answerCallbackQuery отказа
    assert _poll(repo, U1)["focus_idx"] == 0


# G4-16: два получателя с одинаковым именем не сливаются в тексте сводки
def test_g4_16_same_display_name_not_collapsed():
    snap = {
        "cycle_date": "2026-12-22",
        "counters": {
            "recipients": 2,
            "recipients_by_status": {"answered": 2},
            "tasks": 1,
        },
        "rows": [
            {
                "task_uuid": "t1",
                "public_id": "T-1",
                "title": "Задача",
                "assignee": "Аня",
                "person_key": "tg:1",
                "status_code": "answered",
                "status_label": "Готово",
                "comment": None,
            },
            {
                "task_uuid": "t1",
                "public_id": "T-1",
                "title": "Задача",
                "assignee": "Аня",
                "person_key": "tg:2",
                "status_code": "answered",
                "status_label": "Готово",
                "comment": None,
            },
        ],
    }
    text = p_render(snap)
    # Two different TG IDs remain two lines under one card title.
    assert text.count("Задача") == 1
    assert text.count("Аня — Готово") == 2


def p_render(snap):
    from commune_secretary.yougile_pilot import YougilePilot

    return YougilePilot._render_summary(snap)


# G4-17: явный NO_RESPONSE без доказанной доставки — not_polled, не no_response
def test_g4_17_explicit_no_response_requires_delivery():
    from tests.surveys.test_surveys import COL_IN_WORK, ROSTER, SA, _t

    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [_t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    person = next(p for i in plan.items for p in i.assignees)
    responses = [Response("u1", person, AnswerState.NO_RESPONSE, None)]
    s = SummaryBuilder().build(plan, responses)
    assert s.no_response == []
    assert s.not_polled == ["u1"]


# G4-18 + G4-24: сводка ограничена лимитом Telegram и берёт дату из цикла
def test_g4_18_24_summary_bounded_and_date_from_cycle():
    rows = []
    for i in range(200):
        rows.append(
            {
                "task_uuid": f"t{i}",
                "public_id": f"RNDM-{i}",
                "title": "Очень длинное название " * 20,
                "assignee": "Участник",
                "person_key": f"tg:{i}",
                "status_code": "answered",
                "status_label": "Готово",
                "comment": "длинный комментарий " * 100,
            }
        )
    snap = {
        "cycle_date": "2026-12-29",
        "counters": {
            "recipients": 200,
            "recipients_by_status": {"answered": 200},
            "tasks": 200,
        },
        "rows": rows,
    }
    from commune_secretary.publication_delivery import measure_message
    from commune_secretary.surveys.publication import render_summary_messages

    text = p_render(snap)
    # 0.2.4: no truncation at 4096; normal Rich content goes to 32768 and
    # real overflow is split into several valid messages without data loss.
    assert len(text) > 4096
    assert "29 декабря 2026" in text
    assert "Показаны не все строки" not in text
    assert text.count("длинный комментарий") == 200 * 100
    parts = render_summary_messages(snap)
    assert len(parts) > 1
    assert all(not measure_message(p)["errors"] for p in parts)


# G4-19: угловые скобки в обычном тексте не стирают содержимое
def test_g4_19_plain_angle_brackets_preserved():
    raw = "Проверить <ID> и <https://example.test/a>, если A < B"
    assert html_to_readable(raw) == raw
    assert html_to_readable("<p>абзац</p>") == "абзац"


# G4-20: строка-чеклист после шапки не съедается парсером
def test_g4_20_header_keeps_checklist_line():
    h, rest = parse_header("Ведущий собрания: Вед\nНачало собрания: 21:00\n- [ ] Дежурный пункт\n")
    assert h.host == "Вед"
    assert rest.startswith("- [ ] Дежурный пункт")


# G4-21: Rich-протокол несёт тот же блок ограничений, что и текст
def test_g4_21_rich_has_completeness_footer():
    page = MeetingPage(
        page_uuid="p1",
        title="Собрание 22.12.2026",
        content_markdown="Ведущий собрания: Вед\nНачало собрания: 21:00\n",
    )
    out = MeetingBuilder().build(
        BuildInput(page=page, meeting_date="2026-12-22", board_events=[], tasks={})
    )
    rich = str(build_rich_message(out.doc).rich_message)
    assert "Ограничения документа" in rich


# G4-22: source_complete плана следует полноте источника, а не checksum
@pytest.mark.asyncio
async def test_g4_22_plan_source_complete_reflects_source(tmp_path):
    class IncompleteSource(FakeSource):
        def list_open_tasks(self):
            from commune_secretary.yougile.source import Result

            return Result(items=list(self.tasks), complete=False)

    p, *_ = make_pilot(tmp_path, source=IncompleteSource(tasks=[task("t1", "T-1", "Аня")]))
    _, payload = p._build_plan(msk(2026, 12, 22, 12, 0))
    assert payload["source_complete"] is False
    assert payload["checksum"]


# G4-23: догон pending updates не ограничен первыми 500
def test_g4_23_pending_updates_pagination(tmp_path):
    from commune_secretary.storage import Repo, connect

    repo = Repo(connect(str(tmp_path / "s.db")))
    for i in range(1, 6):
        repo.enqueue_update(i, "{}")
    page1 = repo.list_pending_updates(limit=2)
    page2 = repo.list_pending_updates(limit=2, after_id=int(page1[-1]["update_id"]))
    page3 = repo.list_pending_updates(limit=2, after_id=int(page2[-1]["update_id"]))
    assert [r["update_id"] for r in page1 + page2 + page3] == [1, 2, 3, 4, 5]


# G4-26: запоздалая сводка логируется один раз
@pytest.mark.asyncio
async def test_g4_26_summary_missed_logged_once(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await p.tick(msk(2026, 12, 23, 10, 0))
    await p.tick(msk(2026, 12, 23, 10, 1))
    n = repo.conn.execute(
        "SELECT COUNT(*) AS n FROM event_log WHERE kind='yougile_summary_missed'"
    ).fetchone()["n"]
    assert n == 1


# T03b (end-to-end): отзыв допуска между замороженным планом и отправкой
@pytest.mark.asyncio
async def test_t03b_revoked_after_plan_not_sent(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 11, 59))
    await p._freeze_plan(msk(2026, 12, 22, 12, 0))
    repo.set_member_state(U2, MembershipState.PENDING, msk(2026, 12, 22, 12, 1))
    await p.tick(msk(2026, 12, 22, 12, 5))
    assert len(api.messages(U1, "sendMessage")) == 1
    assert api.messages(U2, "sendMessage") == []
    assert _poll(repo, U2)["state"] == "not_delivered"
    row = repo.conn.execute(
        "SELECT state FROM yougile_delivery WHERE action_key=?",
        (action_key("survey", p.pilot_date, str(U2)),),
    ).fetchone()
    assert row["state"] == "not_delivered"


# T21: рестарт после окна цикла не запускает повторный/исторический цикл
@pytest.mark.asyncio
async def test_t21_restart_after_cycle_cutoff_no_actions(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    p2, repo2, api2, *_ = make_pilot(tmp_path)
    await p2.tick(msk(2026, 12, 23, 12, 1))  # после protocol_retry_until
    await p2.tick(msk(2026, 12, 29, 12, 0))  # не пилотная дата
    assert api2.calls == []


# ---- Второй круг G4 (re-review 59b9095) ----
def test_g4r2_focus_migration_from_old_schema(tmp_path):
    """Старая yougile_polls (focus_idx NOT NULL DEFAULT 0) мигрирует без потери."""
    import sqlite3

    from commune_secretary.storage import connect

    db = tmp_path / "old.db"
    raw = sqlite3.connect(db)
    raw.executescript(
        "CREATE TABLE yougile_polls (cycle_date TEXT NOT NULL, tg_user_id INTEGER NOT NULL,"
        " version INTEGER NOT NULL DEFAULT 1, items_json TEXT NOT NULL, message_id INTEGER,"
        " state TEXT NOT NULL DEFAULT 'prepared', focus_idx INTEGER NOT NULL DEFAULT 0,"
        " delivered_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " PRIMARY KEY (cycle_date, tg_user_id, version));"
        "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,state,"
        " focus_idx,created_at,updated_at) VALUES('2026-12-22',1,1,'[]','delivered',0,'x','x');"
    )
    raw.commit()
    raw.close()
    conn = connect(str(db))
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(yougile_polls)")}
    assert "comment_focus" in cols and "focus_idx" in cols
    row = conn.execute("SELECT focus_idx, comment_focus FROM yougile_polls").fetchone()
    assert row["focus_idx"] == 0 and row["comment_focus"] is None
    conn.execute("UPDATE yougile_polls SET comment_focus=NULL WHERE tg_user_id=1")
    conn.execute("UPDATE yougile_polls SET comment_focus=0 WHERE tg_user_id=1")
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_g4r2_deadline_after_claim_prevents_send(tmp_path):
    p, repo, api, clock, *_ = make_pilot(tmp_path, clock_now=msk(2026, 12, 22, 21, 29, 59))
    orig = p._claim_action

    def claim_then_cross(akey, now):
        ok = orig(akey, now)
        if ok:
            clock.set(msk(2026, 12, 22, 21, 30, 1))
        return ok

    p._claim_action = claim_then_cross
    await p.tick(msk(2026, 12, 22, 21, 29, 59))
    assert api.messages(U1, "sendMessage") == []
    assert api.messages(U2, "sendMessage") == []
    states = {
        int(r["tg_user_id"]): r["state"]
        for r in repo.conn.execute(
            "SELECT tg_user_id, state FROM yougile_delivery WHERE kind='survey'"
        ).fetchall()
    }
    assert states[U1] == "not_delivered" and states[U2] == "prepared"


@pytest.mark.asyncio
async def test_g4r2_429_at_deadline_finalizes_not_delivered(tmp_path):
    p, repo, _api, clock, *_ = make_pilot(tmp_path, clock_now=msk(2026, 12, 22, 12, 0))
    await p.tick(msk(2026, 12, 22, 12, 0))
    akey = action_key("survey", p.pilot_date, str(U1))
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='prepared', attempts=1 WHERE action_key=?",
            (akey,),
        )
        c.execute("UPDATE yougile_polls SET state='prepared' WHERE tg_user_id=?", (U1,))
    assert p._claim_action(akey, msk(2026, 12, 22, 21, 29, 59)) is True
    clock.set(msk(2026, 12, 22, 21, 30, 1))
    outcome = p._retry_or_fail(
        akey,
        msk(2026, 12, 22, 21, 29, 59),
        TelegramError(429, "retry_after 5"),
        p.bounds["deadline"],
    )
    assert outcome == "not_delivered"
    assert (
        repo.conn.execute(
            "SELECT state FROM yougile_delivery WHERE action_key=?", (akey,)
        ).fetchone()["state"]
        == "not_delivered"
    )


@pytest.mark.asyncio
async def test_g4r2_summary_render_cross_midnight_not_sent(tmp_path):
    p, repo, api, clock, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await p._freeze_summary(msk(2026, 12, 22, 21, 30))
    assert p._cycle_row()["summary_snapshot"]
    clock.set(msk(2026, 12, 22, 23, 59, 59))
    orig_claim = p._claim_action

    def claim_then_cross(key, now):
        ok = orig_claim(key, now)
        if ok:
            clock.set(msk(2026, 12, 23, 0, 0, 1))
        return ok

    p._claim_action = claim_then_cross
    await p._publish_summary(msk(2026, 12, 22, 23, 59, 59))
    assert api.messages(-100500, "sendRichMessage") == []
    row = repo.conn.execute("SELECT state FROM yougile_delivery WHERE kind='summary'").fetchone()
    assert row["state"] == "not_delivered"


@pytest.mark.asyncio
async def test_g4r2_stale_answer_update_does_not_override_newer(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback(
        "cq-new", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5), update_id=100
    )
    await p.handle_callback(
        "cq-old", U1, U1, mid, f"yg:s:{tag}:0:1:w", msk(2026, 12, 22, 12, 4), update_id=99
    )
    row = repo.conn.execute(
        "SELECT status FROM yougile_answers WHERE tg_user_id=?", (U1,)
    ).fetchone()
    assert row["status"] == "done"


@pytest.mark.asyncio
async def test_g4r2_recover_replays_timely_answer_before_summary(tmp_path):
    from commune_secretary.app import App
    from commune_secretary.llm.mock import MockLLM

    p, repo, api, clock, src, s = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    tag = p._cycle_tag()
    upd = {
        "update_id": 501,
        "callback_query": {
            "id": "late-by-restart",
            "from": {"id": U1},
            "data": f"yg:s:{tag}:0:1:d",
            "message": {
                "message_id": int(poll["message_id"]),
                "chat": {"id": U1, "type": "private"},
            },
        },
    }
    repo.enqueue_update(501, json.dumps(upd, ensure_ascii=False))
    with repo.tx() as c:
        c.execute(
            "UPDATE update_queue SET received_at=? WHERE update_id=501",
            ("2026-12-22T18:29:59+00:00",),  # 21:29:59 MSK
        )
    clock.set(msk(2026, 12, 22, 21, 30, 0))
    app2 = App(s, repo, api, clock, MockLLM())
    await app2.recover()
    assert repo.get_update_row(501)["status"] == "done"
    row = repo.conn.execute(
        "SELECT status FROM yougile_answers WHERE tg_user_id=?", (U1,)
    ).fetchone()
    assert row["status"] == "done"
    snap = json.loads(p._cycle_row()["summary_snapshot"])
    assert any(
        r["person_key"] == f"tg:{U1}" and r["status_code"] == "answered" for r in snap["rows"]
    )


@pytest.mark.asyncio
async def test_g4r2_summary_waits_for_pending_timely_update(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    pilot_upd = {
        "update_id": 602,
        "callback_query": {
            "id": "pending-pilot",
            "from": {"id": U1},
            "data": f"yg:s:{p._cycle_tag()}:0:1:d",
            "message": {"message_id": _poll(repo)["message_id"], "chat": {"id": U1, "type": "private"}},
        },
    }
    repo.enqueue_update(602, json.dumps(pilot_upd, ensure_ascii=False))
    with repo.tx() as c:
        c.execute(
            "UPDATE update_queue SET received_at=? WHERE update_id=602",
            ("2026-12-22T18:29:59+00:00",),
        )
    await p.tick(msk(2026, 12, 22, 21, 30))
    assert p._cycle_row()["summary_snapshot"] is None
    repo.finish_update(602)
    await p.tick(msk(2026, 12, 22, 21, 30))
    assert p._cycle_row()["summary_snapshot"] is not None


@pytest.mark.asyncio
async def test_g4r3_unrelated_pending_does_not_block_summary(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    repo.enqueue_update(
        601,
        json.dumps(
            {"update_id": 601, "message": {"chat": {"id": -1, "type": "supergroup"}, "text": "x"}}
        ),
    )
    with repo.tx() as c:
        c.execute(
            "UPDATE update_queue SET received_at=? WHERE update_id=601",
            ("2026-12-22T18:29:59+00:00",),
        )
    await p.tick(msk(2026, 12, 22, 21, 30))
    assert p._cycle_row()["summary_snapshot"] is not None


# ---- Третий круг G4 (re-review 999c64b) ----
@pytest.mark.asyncio
async def test_g4r3_migrated_null_update_id_does_not_override_newer(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback(
        "cq1", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5), update_id=100
    )
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_answers SET status_update_id=NULL, comment_update_id=NULL,"
            " source_update_id=NULL, updated_at='2026-12-22T11:10:00+00:00'"
        )
    await p.handle_callback(
        "cq-old", U1, U1, mid, f"yg:s:{tag}:0:1:w", msk(2026, 12, 22, 12, 4), update_id=99
    )
    row = repo.conn.execute(
        "SELECT status FROM yougile_answers WHERE tg_user_id=?", (U1,)
    ).fetchone()
    assert row["status"] == "done"


@pytest.mark.asyncio
async def test_g4r3_comment_does_not_block_newer_status(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback(
        "cq1", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5), update_id=100
    )
    await p.handle_callback(
        "cq-c", U1, U1, mid, f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 6), update_id=101
    )
    assert (
        await p.handle_text(U1, U1, "комментарий", msk(2026, 12, 22, 12, 7), update_id=105) is True
    )
    await p.handle_callback(
        "cq2", U1, U1, mid, f"yg:s:{tag}:0:1:w", msk(2026, 12, 22, 12, 8), update_id=102
    )
    row = repo.conn.execute(
        "SELECT status, comment FROM yougile_answers WHERE tg_user_id=?", (U1,)
    ).fetchone()
    assert row["status"] == "in_progress"
    assert row["comment"] == "комментарий"


@pytest.mark.asyncio
async def test_g4r3_old_text_does_not_attach_to_newer_comment_choice(tmp_path):
    tasks = [task("t1", "T-1", "Аня"), task("t2", "T-2", "Аня")]
    p, repo, api, *_ = make_pilot(tmp_path, source=FakeSource(tasks=tasks))
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback(
        "a0", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5), update_id=100
    )
    await p.handle_callback(
        "a1", U1, U1, mid, f"yg:s:{tag}:1:1:d", msk(2026, 12, 22, 12, 6), update_id=101
    )
    # выбор комментария к задаче 2 (update 105)
    await p.handle_callback(
        "c1", U1, U1, mid, f"yg:c:{tag}:1:1", msk(2026, 12, 22, 12, 7), update_id=105
    )
    # восстановленный старый текст update 104 не привязывается
    assert (
        await p.handle_text(U1, U1, "старый текст", msk(2026, 12, 22, 12, 7, 30), update_id=104)
        is True
    )
    row = repo.conn.execute(
        "SELECT comment FROM yougile_answers WHERE task_uuid='t2' AND tg_user_id=?", (U1,)
    ).fetchone()
    assert row["comment"] is None
    # более новый текст сохраняется к выбранной задаче
    assert (
        await p.handle_text(U1, U1, "новый текст", msk(2026, 12, 22, 12, 8), update_id=106) is True
    )
    row = repo.conn.execute(
        "SELECT comment FROM yougile_answers WHERE task_uuid='t2' AND tg_user_id=?", (U1,)
    ).fetchone()
    assert row["comment"] == "новый текст"


@pytest.mark.asyncio
async def test_g4r3_cancelled_navigation_clears_comment_expectation(tmp_path):
    import asyncio

    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback(
        "a0", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5), update_id=100
    )
    await p.handle_callback(
        "c0", U1, U1, mid, f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 6), update_id=101
    )
    assert _poll(repo, U1)["comment_focus"] == 0

    async def cancel_refresh(*a, **kw):
        raise asyncio.CancelledError

    p._ui_refresh_clicked = cancel_refresh
    with pytest.raises(asyncio.CancelledError):
        await p.handle_callback(
            "n0", U1, U1, mid, f"yg:n:{tag}:0:1", msk(2026, 12, 22, 12, 7), update_id=102
        )
    assert _poll(repo, U1)["comment_focus"] is None


@pytest.mark.asyncio
async def test_g4r3_comment_arm_requires_answer_and_hold_no_delete(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    # 0.2.1: комментарий разрешён до выбора статуса (черновик без ответа)
    await p.handle_callback(
        "c0", U1, U1, mid, f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 5), update_id=100
    )
    assert _poll(repo, U1)["comment_focus"] == 0
    p.mode = "delivery_hold"
    before = len([c for c in api.calls if c.method in ("sendMessage", "editMessageText")])
    ok = await p.handle_text(U1, U1, "текст в hold", msk(2026, 12, 22, 12, 8), update_id=103)
    assert ok is True
    assert any(
        r["comment"] == "текст в hold"
        for r in repo.conn.execute("SELECT comment FROM yougile_task_comments")
    )
    # hold сохраняет комментарий без статуса и не шлёт/не редактирует сообщения
    assert len([c for c in api.calls if c.method in ("sendMessage", "editMessageText")]) == before
    # после выбора статуса комментарий переносится в ответ и не теряется
    p.mode = "pilot"
    await p.handle_callback(
        "a0", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 9), update_id=104
    )
    row = repo.conn.execute(
        "SELECT status, comment FROM yougile_answers WHERE tg_user_id=?", (U1,)
    ).fetchone()
    assert row["status"] == "done" and row["comment"] == "текст в hold"


@pytest.mark.asyncio
async def test_g4r3_old_incomplete_plan_blocks_send(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    with repo.tx() as c:
        c.execute("DELETE FROM yougile_delivery")
        c.execute("UPDATE yougile_polls SET state='prepared', message_id=NULL")
        plan = json.loads(
            repo.conn.execute("SELECT plan_json FROM yougile_cycles").fetchone()["plan_json"]
        )
        plan["source_complete"] = False
        c.execute(
            "UPDATE yougile_cycles SET plan_json=? WHERE cycle_date=?",
            (json.dumps(plan), p.cycle_date_str()),
        )
    api2 = type(api)()
    p.api = api2
    await p.tick(msk(2026, 12, 22, 12, 1))
    assert api2.messages(U1, "sendMessage") == []
    assert api2.messages(U2, "sendMessage") == []
    assert api2.calls == []


@pytest.mark.asyncio
async def test_g4r3_cancelled_send_marks_unknown_not_sending(tmp_path):
    import asyncio

    p, repo, api, *_ = make_pilot(tmp_path)

    async def cancel_send(*a, **kw):
        raise asyncio.CancelledError

    api.send_message = cancel_send
    with pytest.raises(asyncio.CancelledError):
        await p.tick(msk(2026, 12, 22, 12, 0))
    row = repo.conn.execute(
        "SELECT state, owner_pid FROM yougile_delivery WHERE kind='survey' ORDER BY tg_user_id LIMIT 1"
    ).fetchone()
    assert row["state"] == "delivery_unknown" and row["owner_pid"] is None


@pytest.mark.asyncio
async def test_g4r3_protocol_ledger_delivered_syncs_cycle_state(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    pakey = action_key("protocol", p.pilot_date, "-100500:77")
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_cycles SET protocol_state='ready', protocol_rich_json='{}'"
            " WHERE cycle_date=?",
            (p.cycle_date_str(),),
        )
        c.execute(
            "INSERT OR REPLACE INTO yougile_delivery(action_key, cycle_date, kind, state,"
            " message_id, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
            (pakey, p.cycle_date_str(), "protocol", "delivered", 42, "x", "x"),
        )
    p.recover(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["protocol_state"] == "delivered"


@pytest.mark.asyncio
async def test_g4r3_long_retry_after_not_clipped(tmp_path):
    p, repo, _api, clock, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    akey = action_key("survey", p.pilot_date, str(U1))
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='prepared', attempts=0 WHERE action_key=?",
            (akey,),
        )
        c.execute("UPDATE yougile_polls SET state='prepared' WHERE tg_user_id=?", (U1,))
    assert p._claim_action(akey, msk(2026, 12, 22, 12, 0)) is True
    outcome = p._retry_or_fail(
        akey,
        msk(2026, 12, 22, 12, 0),
        TelegramError(429, "retry_after 600"),
        p.bounds["deadline"],
    )
    assert outcome == "retry"
    row = repo.conn.execute(
        "SELECT not_before FROM yougile_delivery WHERE action_key=?", (akey,)
    ).fetchone()
    nb = row["not_before"]
    assert nb is not None and "09:10:00" in nb  # 600 секунд (UTC), не обрезано до 300


@pytest.mark.asyncio
async def test_g4r3_mixed_duplicate_allowed_pair_no_false_no_address(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    plan = json.loads(p._cycle_row()["plan_json"])
    item = plan["items"][0]
    dup = json.loads(json.dumps(item))
    dup["assignments"] = [
        {
            **item["assignments"][0],
            "tg_user_id": U2,
            "delivery_eligible": True,
            "admitted": True,
            "excluded_reason": None,
        }
    ]
    plan["items"] = [item, dup]
    snap = p._build_summary(msk(2026, 12, 22, 21, 30), plan)
    assert snap["counters"]["tasks_without_address"] == 0
    rows = [r for r in snap["rows"] if r["task_uuid"] == item["task_uuid"]]
    assert len(rows) == 2  # оба соисполнителя видны, один не опрошен
    assert rows[0]["person_key"] == f"tg:{U1}" and rows[0]["eligible"] is True
    assert rows[1]["person_key"] == f"tg:{U2}" and rows[1]["eligible"] is False
    assert rows[1]["status_code"] == "not_polled"


def test_g4r3_comment_button_encodes_actual_version():
    from commune_secretary.yougile_pilot import YougilePilot

    p = object.__new__(YougilePilot)
    p.pilot_date = __import__("datetime").date(2026, 12, 22)
    text, kb = p._poll_screen(
        [{"task_uuid": "t1", "title": "T", "public_id": "T-1"}], 0, {}, version=7
    )
    datas = [btn["callback_data"] for row in kb["inline_keyboard"] for btn in row]
    assert any(d.endswith(":7:d") for d in datas)
    assert any(d.startswith("yg:c:") and d.endswith(":7") for d in datas)


def test_g4r3_readable_url_params_not_corrupted():
    raw = "https://example.test/?a=1&copy=2&amp;b=3"
    assert html_to_readable(raw) == "https://example.test/?a=1&copy=2&b=3"


# ---- Четвёртый круг G4 (re-review 86f6481) ----
@pytest.mark.asyncio
async def test_g4r4_cancelled_update_releases_claim(tmp_path):
    from commune_secretary.app import App
    from commune_secretary.llm.mock import MockLLM

    p, repo, api, clock, src, s = make_pilot(tmp_path)
    app = App(s, repo, api, clock, MockLLM())

    async def cancel(*a, **kw):
        raise __import__("asyncio").CancelledError

    app._dispatch = cancel
    upd = {
        "update_id": 7001,
        "message": {
            "chat": {"id": U1, "type": "private"},
            "from": {"id": U1},
            "text": "x",
            "message_id": 1,
        },
    }
    repo.enqueue_update(7001, json.dumps(upd, ensure_ascii=False))
    with pytest.raises(__import__("asyncio").CancelledError):
        await app.handle_update(upd)
    row = repo.get_update_row(7001)
    assert row["status"] == "pending" and row["attempts"] == 1
    assert not repo.conn.execute("SELECT 1 FROM processed_updates WHERE update_id=7001").fetchone()


@pytest.mark.asyncio
async def test_g4r4_barrier_ignores_stranger_private_text(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    upd = {
        "update_id": 7002,
        "message": {
            "chat": {"id": 99999, "type": "private"},
            "from": {"id": 99999},
            "text": "чужой",
            "message_id": 1,
        },
    }
    repo.enqueue_update(7002, json.dumps(upd, ensure_ascii=False))
    with repo.tx() as c:
        c.execute(
            "UPDATE update_queue SET received_at=? WHERE update_id=7002",
            ("2026-12-22T18:29:59+00:00",),
        )
    await p.tick(msk(2026, 12, 22, 21, 30))
    assert p._cycle_row()["summary_snapshot"] is not None


@pytest.mark.asyncio
async def test_g4r4_retry_skips_active_user_chain(tmp_path):
    import asyncio

    from commune_secretary.app import App
    from commune_secretary.llm.mock import MockLLM

    p, repo, api, clock, src, s = make_pilot(tmp_path)
    app = App(s, repo, api, clock, MockLLM())
    upd = {
        "update_id": 7003,
        "message": {
            "chat": {"id": U1, "type": "private"},
            "from": {"id": U1},
            "text": "x",
            "message_id": 1,
        },
    }
    repo.enqueue_update(7003, json.dumps(upd, ensure_ascii=False))
    dummy = asyncio.create_task(asyncio.Event().wait())
    app._chains[U1] = dummy
    try:
        n = await app._retry_pending_updates_once()
        assert n == 0
        assert repo.get_update_row(7003)["status"] == "pending"
    finally:
        dummy.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dummy


def test_g4r4_migration_from_999c64b_preserves_status_order(tmp_path):
    import sqlite3

    from commune_secretary.storage import connect

    db = tmp_path / "old2.db"
    raw = sqlite3.connect(db)
    raw.executescript(
        "CREATE TABLE yougile_answers (cycle_date TEXT NOT NULL, plan_version INTEGER NOT NULL,"
        " task_uuid TEXT NOT NULL, tg_user_id INTEGER NOT NULL, status TEXT NOT NULL,"
        " comment TEXT, answered_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " source_update_id INTEGER, PRIMARY KEY(cycle_date,plan_version,task_uuid,tg_user_id));"
        "CREATE TABLE yougile_polls (cycle_date TEXT NOT NULL, tg_user_id INTEGER NOT NULL,"
        " version INTEGER NOT NULL DEFAULT 1, items_json TEXT NOT NULL, message_id INTEGER,"
        " state TEXT NOT NULL DEFAULT 'prepared', focus_idx INTEGER NOT NULL DEFAULT 0,"
        " comment_focus INTEGER, delivered_at TEXT, created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL, PRIMARY KEY(cycle_date,tg_user_id,version));"
        "INSERT INTO yougile_answers VALUES('2026-12-22',1,'t1',1,'done',NULL,"
        "'2026-12-22T09:01:00+00:00','2026-12-22T09:05:00+00:00',4);"
        "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,state,comment_focus,"
        "created_at,updated_at) VALUES('2026-12-22',1,1,'[]','delivered',0,'x','x');"
    )
    raw.commit()
    raw.close()
    conn = connect(str(db))
    a = conn.execute("SELECT status_update_id, comment_update_id FROM yougile_answers").fetchone()
    # H01/H02 (отменяет прежнее прочтение общего ID как комментарного):
    # без комментария это достоверный статусный ID; comment_update_id не пишем.
    assert a["status_update_id"] == 4 and a["comment_update_id"] is None
    p = conn.execute(
        "SELECT comment_focus, comment_context_update_id FROM yougile_polls"
    ).fetchone()
    assert p["comment_focus"] is None and p["comment_context_update_id"] is None
    conn.close()


@pytest.mark.asyncio
async def test_g4r4_text_without_arm_blocks_late_comment_button(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback(
        "a1", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5), update_id=100
    )
    assert (
        await p.handle_text(U1, U1, "не комментарий", msk(2026, 12, 22, 12, 6), update_id=103)
        is False
    )
    await p.handle_callback(
        "c-old", U1, U1, mid, f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 5, 30), update_id=102
    )
    assert _poll(repo, U1)["comment_focus"] is None


@pytest.mark.asyncio
async def test_g4r4_stale_status_does_not_clear_newer_comment_arm(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback(
        "a1", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5), update_id=100
    )
    await p.handle_callback(
        "c1", U1, U1, mid, f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 6), update_id=103
    )
    assert _poll(repo, U1)["comment_focus"] == 0
    await p.handle_callback(
        "a-old", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5, 30), update_id=102
    )
    assert _poll(repo, U1)["comment_focus"] == 0


@pytest.mark.asyncio
async def test_g4r4_cancelled_main_callback_clears_comment_arm(tmp_path):
    import asyncio

    from commune_secretary.app import App
    from commune_secretary.llm.mock import MockLLM

    p, repo, api, clock, src, s = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback(
        "a1", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5), update_id=100
    )
    await p.handle_callback(
        "c1", U1, U1, mid, f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 6), update_id=101
    )
    app = App(s, repo, api, clock, MockLLM())

    async def cancel(*a, **kw):
        raise asyncio.CancelledError

    app.controller.handle_callback = cancel
    with pytest.raises(asyncio.CancelledError):
        await app._handle_callback_query(
            {
                "id": "legacy-cb",
                "from": {"id": U1},
                "data": "q1:1:st:d",
                "message": {"message_id": mid, "chat": {"id": U1, "type": "private"}},
            },
            event_at=msk(2026, 12, 22, 12, 7),
            update_id=102,
        )
    assert _poll(repo, U1)["comment_focus"] is None


def test_g4r4_total_pages_conflict_and_bad_type():
    from tests.yougile.test_mcp_source import _SearchTasksTransport, _src

    t = _SearchTasksTransport(
        {
            None: {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "items": [{"id": "A", "title": "X"}],
                                "totalItems": 3,
                                "nextCursor": "b",
                            }
                        ),
                    }
                ]
            },
            "b": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "items": [{"id": "B", "title": "Y"}],
                                "totalItems": 2,
                                "nextCursor": None,
                            }
                        ),
                    }
                ]
            },
        }
    )
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.complete is False
    assert any("total" in str(e) for e in res.errors)
    t2 = _SearchTasksTransport(
        {
            None: {
                "content": [{"type": "text", "text": json.dumps({"items": [], "totalItems": "1"})}]
            }
        }
    )
    s2 = _src(t2)
    s2.initialize()
    res2 = s2.list_open_tasks()
    assert res2.complete is False and res2.errors


@pytest.mark.asyncio
async def test_g4r4_incomplete_plan_blocks_even_if_diagnostics_fail(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    with repo.tx() as c:
        c.execute("DELETE FROM yougile_delivery")
        c.execute("UPDATE yougile_polls SET state='prepared', message_id=NULL")
        plan = json.loads(
            repo.conn.execute("SELECT plan_json FROM yougile_cycles").fetchone()["plan_json"]
        )
        plan["source_complete"] = False
        c.execute(
            "UPDATE yougile_cycles SET plan_json=? WHERE cycle_date=?",
            (json.dumps(plan), p.cycle_date_str()),
        )

    def boom(*a, **kw):
        raise RuntimeError("disk full")

    repo.log = boom
    api2 = type(api)()
    p.api = api2
    await p._send_polls(msk(2026, 12, 22, 12, 1))
    assert api2.calls == []


@pytest.mark.asyncio
async def test_g4r4_protocol_state_synced_without_recover(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    pakey = action_key("protocol", p.pilot_date, "-100500:77")
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_cycles SET protocol_state='ready', protocol_rich_json='{}' WHERE cycle_date=?",
            (p.cycle_date_str(),),
        )
        c.execute(
            "INSERT OR REPLACE INTO yougile_delivery(action_key, cycle_date, kind, state, created_at, updated_at) VALUES(?,?,?,?,?,?)",
            (pakey, p.cycle_date_str(), "protocol", "not_delivered", "x", "x"),
        )
    await p._run_protocol(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["protocol_state"] == "not_delivered"
    assert not [c for c in api.calls if c.method == "sendRichMessage"]


@pytest.mark.asyncio
async def test_g4r4_poll_v2_cycle_accepted_and_summarized(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    with repo.tx() as c:
        c.execute("UPDATE yougile_polls SET version=2 WHERE tg_user_id=?", (U1,))
        c.execute(
            "UPDATE yougile_cycles SET plan_version=2 WHERE cycle_date=?", (p.cycle_date_str(),)
        )
    await p.handle_callback(
        "v2", U1, U1, mid, f"yg:s:{tag}:0:2:d", msk(2026, 12, 22, 12, 5), update_id=200
    )
    row = repo.conn.execute(
        "SELECT status FROM yougile_answers WHERE tg_user_id=? AND plan_version=2", (U1,)
    ).fetchone()
    assert row is not None and row["status"] == "done"
    plan = json.loads(p._cycle_row()["plan_json"])
    plan["plan_version"] = 2
    snap = p._build_summary(msk(2026, 12, 22, 21, 30), plan)
    assert any(
        r["person_key"] == f"tg:{U1}" and r["status_code"] == "answered" for r in snap["rows"]
    )


def test_g4r4_numeric_entities_uppercase_x_and_url():
    assert html_to_readable("&#x41; &#X41; &#65; &amp;") == "A A A &"
    assert html_to_readable("?id=123&copy=1&notable=Y") == "?id=123&copy=1&notable=Y"


# ---- Пятый круг G4 (re-review 7ee2dea) ----
def test_g4r5_migration_clears_86f_status_id_and_legacy_arm(tmp_path):
    import sqlite3

    from commune_secretary.storage import connect

    db = tmp_path / "old3.db"
    raw = sqlite3.connect(db)
    raw.executescript(
        "CREATE TABLE update_queue (update_id INTEGER PRIMARY KEY, payload TEXT NOT NULL,"
        " status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,"
        " last_error TEXT, received_at TEXT NOT NULL, processed_at TEXT);"
        "CREATE TABLE yougile_answers (cycle_date TEXT NOT NULL, plan_version INTEGER NOT NULL,"
        " task_uuid TEXT NOT NULL, tg_user_id INTEGER NOT NULL, status TEXT NOT NULL,"
        " comment TEXT, answered_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " source_update_id INTEGER, status_update_id INTEGER, comment_update_id INTEGER,"
        " PRIMARY KEY(cycle_date,plan_version,task_uuid,tg_user_id));"
        "CREATE TABLE yougile_polls (cycle_date TEXT NOT NULL, tg_user_id INTEGER NOT NULL,"
        " version INTEGER NOT NULL DEFAULT 1, items_json TEXT NOT NULL, message_id INTEGER,"
        " state TEXT NOT NULL DEFAULT 'prepared', focus_idx INTEGER NOT NULL DEFAULT 0,"
        " comment_focus INTEGER, comment_context_update_id INTEGER, delivered_at TEXT,"
        " created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " PRIMARY KEY(cycle_date,tg_user_id,version));"
        "INSERT INTO update_queue(update_id,payload,status,received_at) VALUES(5,'{}','done','x');"
        "INSERT INTO yougile_answers VALUES('2026-12-22',1,'t1',1,'done',NULL,"
        "'2026-12-22T09:01:00+00:00','2026-12-22T09:05:00+00:00',4,4,4);"
        "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,state,comment_focus,"
        "created_at,updated_at) VALUES('2026-12-22',1,1,'[]','delivered',0,'x','x');"
    )
    raw.commit()
    raw.close()
    conn = connect(str(db))
    a = conn.execute("SELECT status_update_id, comment_update_id FROM yougile_answers").fetchone()
    # H01/H02: без текста комментария общий ID 86f — статусный;
    # comment_update_id без комментария не храним.
    assert a["status_update_id"] == 4 and a["comment_update_id"] is None
    p = conn.execute(
        "SELECT comment_focus, comment_context_update_id FROM yougile_polls"
    ).fetchone()
    assert p["comment_focus"] is None and p["comment_context_update_id"] == 5
    conn.close()


def test_g4r5_migrated_status_fallback_uses_last_update_time():
    from commune_secretary.yougile_pilot import YougilePilot

    row = {
        "source_update_id": None,
        "status_update_id": None,
        "answered_at": "2026-12-22T09:01:00+00:00",
        "updated_at": "2026-12-22T09:05:00+00:00",
    }
    stale = YougilePilot._event_stale(7, row, "status_update_id", msk(2026, 12, 22, 12, 3))
    fresh = YougilePilot._event_stale(8, row, "status_update_id", msk(2026, 12, 22, 12, 6))
    assert stale is True and fresh is False


@pytest.mark.asyncio
async def test_g4r5_stale_context_status_does_not_refresh_screen(tmp_path):
    tasks = [task("t1", "T-1", "Аня"), task("t2", "T-2", "Аня")]
    p, repo, api, *_ = make_pilot(tmp_path, source=FakeSource(tasks=tasks))
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback(
        "a1", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5), update_id=100
    )
    await p.handle_callback(
        "a2", U1, U1, mid, f"yg:s:{tag}:1:1:d", msk(2026, 12, 22, 12, 5, 30), update_id=101
    )
    await p.handle_callback(
        "c2", U1, U1, mid, f"yg:c:{tag}:1:1", msk(2026, 12, 22, 12, 6), update_id=103
    )
    before_edits = len([c for c in api.calls if c.method == "editMessageText"])
    # старый статус задачи 0 (update 102) не должен перерисовывать экран с B на A
    await p.handle_callback(
        "a-old", U1, U1, mid, f"yg:s:{tag}:0:1:w", msk(2026, 12, 22, 12, 5, 45), update_id=102
    )
    after_edits = len([c for c in api.calls if c.method == "editMessageText"])
    assert after_edits == before_edits
    assert _poll(repo, U1)["comment_focus"] == 1


def test_g4r5_total_single_page_conflict_and_null_contract():
    from tests.yougile.test_mcp_source import _SearchTasksTransport, _src

    t = _SearchTasksTransport(
        {
            None: {
                "content": [
                    {"type": "text", "text": json.dumps({"items": [], "totalItems": 0, "total": 7})}
                ]
            }
        }
    )
    s = _src(t)
    s.initialize()
    res = s.list_open_tasks()
    assert res.complete is False and res.errors
    t2 = _SearchTasksTransport(
        {
            None: {
                "content": [{"type": "text", "text": json.dumps({"items": [], "totalItems": None})}]
            }
        }
    )
    s2 = _src(t2)
    s2.initialize()
    res2 = s2.list_open_tasks()
    assert res2.complete is True and res2.errors == []


@pytest.mark.asyncio
async def test_g4r5_corrupted_plan_values_block_send(tmp_path):
    for value in [
        "",
        "not-json",
        "[]",
        '{"source_complete": 0}',
        '{"source_complete": "false"}',
        '{"source_complete": null}',
    ]:
        p, repo, api, *_ = make_pilot(tmp_path / f"case{abs(hash(value))}")
        await p.tick(msk(2026, 12, 22, 12, 0))
        with repo.tx() as c:
            c.execute("DELETE FROM yougile_delivery")
            c.execute("UPDATE yougile_polls SET state='prepared', message_id=NULL")
            c.execute(
                "UPDATE yougile_cycles SET plan_json=? WHERE cycle_date=?",
                (value, p.cycle_date_str()),
            )
        api2 = type(api)()
        p.api = api2
        await p.tick(msk(2026, 12, 22, 12, 1))
        assert api2.calls == [], value


@pytest.mark.asyncio
async def test_g4r2_old_plan_without_ledger_backfills_and_sends(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    # эмуляция плана, замороженного старым 0.2.0 в shadow (без ledger)
    with repo.tx() as c:
        c.execute("DELETE FROM yougile_delivery")
        c.execute("UPDATE yougile_polls SET state='prepared', message_id=NULL")
    api2 = type(api)()
    p.api = api2
    await p.tick(msk(2026, 12, 22, 12, 1))
    assert len(api2.messages(U1, "sendMessage")) == 1
    assert len(api2.messages(U2, "sendMessage")) == 1


@pytest.mark.asyncio
async def test_g4r2_positive_tg_id_required(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    assert p._may_send(0) is False
    assert p._may_send(-5) is False
    assert p._may_send(U1) is True


@pytest.mark.asyncio
async def test_g4r2_explicit_no_response_row_state_normalized(tmp_path):
    from tests.surveys.test_surveys import COL_IN_WORK, ROSTER, SA, _t

    pl = SurveyPlanner(resolver=IdentityResolver(ROSTER))
    tasks = [_t("u1", COL_IN_WORK, title="A", stickers={SA: "Илья"})]
    plan, _ = pl.build_plan(tasks, cycle_id="c")
    person = next(p for i in plan.items for p in i.assignees)
    s = SummaryBuilder().build(plan, [Response("u1", person, AnswerState.NO_RESPONSE, None)])
    assert s.rows[0]["state"] is None
    assert s.not_polled == ["u1"] and s.no_response == []


def test_g4r2_readable_mixed_html_preserves_angle_text():
    raw = "Первая <br> Вторая <ID> mail <a@example.invalid> A &amp; B"
    out = html_to_readable(raw)
    assert "Первая" in out and "Вторая" in out
    assert "<ID>" in out and "<a@example.invalid>" in out
    assert "A & B" in out
    assert html_to_readable("A &amp; B") == "A & B"


@pytest.mark.asyncio
async def test_g4r2_protocol_history_incomplete_marks_partial(tmp_path):
    from commune_secretary.yougile.models import BoardEvent, EventType

    class HistIncompleteSource(FakeSource):
        def get_board_events(self, board_uuid):
            from commune_secretary.yougile.source import Result

            ev = BoardEvent(
                event_id="e1",
                timestamp=msk(2026, 12, 22, 22, 0),
                task_uuid="t1",
                event_type=EventType.TASK_CREATED,
            )
            return Result(items=[ev], complete=True)

        def get_task(self, uid):
            return task(uid, "T-1", title="Задача")

        def get_task_history(self, uid):
            from commune_secretary.yougile.source import Result

            return Result(items=[], complete=False)

    p, *_ = make_pilot(tmp_path, source=HistIncompleteSource())
    text, meta, _rich = await p._build_protocol(msk(2026, 12, 23, 6, 0))
    assert text is not None
    assert meta["source_complete"] is False
    assert "Ограничения документа" in text


@pytest.mark.asyncio
async def test_g4r2_shadow_does_not_log_summary_missed(tmp_path):
    p, repo, *_ = make_pilot(tmp_path, mode="shadow")
    await p.tick(msk(2026, 12, 22, 12, 0))
    await p.tick(msk(2026, 12, 23, 10, 0))
    n = repo.conn.execute(
        "SELECT COUNT(*) AS n FROM event_log WHERE kind='yougile_summary_missed'"
    ).fetchone()["n"]
    assert n == 0


@pytest.mark.asyncio
async def test_g4r2_freeze_plan_refuses_incomplete_source(tmp_path):
    class IncompleteSource(FakeSource):
        def list_open_tasks(self):
            from commune_secretary.yougile.source import Result

            return Result(items=list(self.tasks), complete=False)

    p, repo, *_ = make_pilot(tmp_path, source=IncompleteSource(tasks=[task("t1", "T-1", "Аня")]))
    await p.tick(msk(2026, 12, 22, 12, 0))
    row = p._cycle_row()
    assert row is not None and not row["plan_json"]
    assert "SOURCE_INCOMPLETE" in (row["protocol_meta"] or "")


# --- раунд 6 (Codex, 19.12.2026): G01–G06 ------------------------------------


def test_g4r6_migration_keeps_distinct_status_update_id(tmp_path):
    import sqlite3

    from commune_secretary.storage import connect
    from commune_secretary.yougile_pilot import YougilePilot

    db = tmp_path / "old6.db"
    raw = sqlite3.connect(db)
    raw.executescript(
        "CREATE TABLE yougile_answers (cycle_date TEXT NOT NULL, plan_version INTEGER NOT NULL,"
        " task_uuid TEXT NOT NULL, tg_user_id INTEGER NOT NULL, status TEXT NOT NULL,"
        " comment TEXT, answered_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
        " source_update_id INTEGER, status_update_id INTEGER, comment_update_id INTEGER,"
        " PRIMARY KEY(cycle_date,plan_version,task_uuid,tg_user_id));"
        "INSERT INTO yougile_answers VALUES('2026-12-22',1,'t1',1,'blocked',NULL,"
        "'2026-12-22T09:01:00+00:00','2026-12-22T09:05:00+00:00',4,6,4);"
    )
    raw.commit()
    raw.close()
    conn = connect(str(db))
    a = dict(conn.execute("SELECT * FROM yougile_answers").fetchone())
    conn.close()
    assert a["status_update_id"] == 6
    assert a["comment_update_id"] is None  # H02: без текста комментария не храним
    assert a["status_updated_at"] == "2026-12-22T09:05:00+00:00"
    assert YougilePilot._event_stale(5, a, "status_update_id", msk(2026, 12, 22, 12, 3)) is True


@pytest.mark.asyncio
async def test_g4r6_migrated_status_time_survives_later_comment(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    repo.conn.execute(
        "INSERT OR REPLACE INTO yougile_answers(cycle_date, plan_version, task_uuid,"
        " tg_user_id, status, comment, answered_at, updated_at, source_update_id,"
        " status_update_id, comment_update_id, status_updated_at)"
        " VALUES('2026-12-22',1,'t1',?,'blocked',NULL,"
        "'2026-12-22T09:01:00+00:00','2026-12-22T09:05:00+00:00',NULL,NULL,NULL,"
        "'2026-12-22T09:05:00+00:00')",
        (U1,),
    )
    repo.conn.commit()
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback(
        "c1", U1, U1, mid, f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 6), update_id=7
    )
    assert (
        await p.handle_text(U1, U1, "поздний комментарий", msk(2026, 12, 22, 12, 7), update_id=8)
        is True
    )
    await p.handle_callback(
        "a-old", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 3), update_id=3
    )
    row = repo.conn.execute(
        "SELECT status, comment, status_updated_at FROM yougile_answers"
        " WHERE task_uuid='t1' AND tg_user_id=?",
        (U1,),
    ).fetchone()
    assert row["status"] == "blocked"
    assert row["comment"] == "поздний комментарий"
    assert row["status_updated_at"] == "2026-12-22T09:05:00+00:00"


@pytest.mark.asyncio
async def test_g4r6_superseded_screen_restores_newer_context(tmp_path):
    import asyncio

    tasks = [task("t1", "T-1", "Аня"), task("t2", "T-2", "Аня")]
    p, repo, api, clock, *_ = make_pilot(tmp_path, source=FakeSource(tasks=tasks))
    await p.tick(msk(2026, 12, 22, 12, 0))
    for uuid in ("t1", "t2"):
        repo.conn.execute(
            "INSERT OR REPLACE INTO yougile_answers(cycle_date, plan_version, task_uuid,"
            " tg_user_id, status, comment, answered_at, updated_at)"
            " VALUES('2026-12-22',1,?,?,'new',NULL,"
            "'2026-12-22T09:00:00+00:00','2026-12-22T09:00:00+00:00')",
            (uuid, U1),
        )
    repo.conn.commit()
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()

    class PausingApi:
        def __init__(self, inner):
            self.inner = inner
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self._paused = False

        def __getattr__(self, name):
            return getattr(self.inner, name)

        async def edit_message_text(self, *a, **kw):
            if not self._paused:
                self._paused = True
                self.entered.set()
                await self.release.wait()
            return await self.inner.edit_message_text(*a, **kw)

    wrapper = PausingApi(api)
    p.api = wrapper
    slow = asyncio.create_task(
        p.handle_callback(
            "a1", U1, U1, mid, f"yg:s:{tag}:0:1:d", msk(2026, 12, 22, 12, 5), update_id=3
        )
    )
    await asyncio.wait_for(wrapper.entered.wait(), 2)
    await p.handle_callback(
        "n", U1, U1, mid, f"yg:n:{tag}:1:1", msk(2026, 12, 22, 12, 5, 10), update_id=4
    )
    await p.handle_callback(
        "c", U1, U1, mid, f"yg:c:{tag}:1:1", msk(2026, 12, 22, 12, 5, 20), update_id=5
    )
    wrapper.release.set()
    await asyncio.wait_for(slow, 2)
    poll = _poll(repo, U1)
    assert poll["focus_idx"] == 1
    assert poll["comment_focus"] == 1
    last = api.last(U1, "editMessageText")
    assert "T-2" in last.payload["text"]
    assert await p.handle_text(U1, U1, "текст к B", msk(2026, 12, 22, 12, 6), update_id=6) is True
    row = repo.conn.execute(
        "SELECT comment FROM yougile_answers WHERE task_uuid='t2' AND tg_user_id=?",
        (U1,),
    ).fetchone()
    assert row is not None and row["comment"] == "текст к B"


@pytest.mark.asyncio
async def test_g4r6_corrupted_plan_does_not_refreeze_over_polls(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    before = repo.conn.execute("SELECT COUNT(*) AS n FROM yougile_polls").fetchone()["n"]
    repo.conn.execute("UPDATE yougile_cycles SET plan_json=NULL")
    repo.conn.commit()
    await p.tick(msk(2026, 12, 22, 12, 1))
    row = p._cycle_row()
    assert row["plan_json"] is None
    assert "CORRUPTED_PLAN" in (row["protocol_meta"] or "")
    n = repo.conn.execute("SELECT COUNT(*) AS n FROM yougile_polls").fetchone()["n"]
    assert n == before
    assert before >= 1
    ev = repo.conn.execute(
        "SELECT COUNT(*) AS n FROM event_log WHERE kind LIKE '%corrupted%'"
    ).fetchone()["n"]
    assert ev >= 1


@pytest.mark.asyncio
async def test_g4r6_duplicate_plan_keys_treated_as_corrupted(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    valid_plan = repo.conn.execute(
        "SELECT plan_json FROM yougile_cycles WHERE cycle_date='2026-12-22'"
    ).fetchone()["plan_json"]
    repo.conn.execute(
        "UPDATE yougile_cycles SET plan_json=?",
        ('{"source_complete": false, "source_complete": true, "items": []}',),
    )
    repo.conn.commit()
    assert p._plan_incomplete() is True
    # после восстановления корректного плана допустима только его сводка (H06)
    repo.conn.execute(
        "UPDATE yougile_cycles SET plan_json=? WHERE cycle_date='2026-12-22'",
        (valid_plan,),
    )
    repo.conn.commit()
    assert p._plan_incomplete() is False


@pytest.mark.asyncio
async def test_g4r6_app_resets_comment_focus_on_media_and_spaced_command(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = _poll(repo, U1)
    mid = int(poll["message_id"])
    tag = p._cycle_tag()
    app, _, _, _ = make_app(
        tmp_path, yougile_mode="pilot", yougile_artifacts_dir=str(tmp_path / "art")
    )
    assert app.yougile is not None
    repo.conn.execute(
        "INSERT OR REPLACE INTO yougile_answers(cycle_date, plan_version, task_uuid,"
        " tg_user_id, status, comment, answered_at, updated_at)"
        " VALUES('2026-12-22',1,'t1',?,'new',NULL,"
        "'2026-12-22T09:00:00+00:00','2026-12-22T09:00:00+00:00')",
        (U1,),
    )
    repo.conn.commit()

    await p.handle_callback(
        "c-a", U1, U1, mid, f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 5), update_id=10
    )
    assert _poll(repo, U1)["comment_focus"] == 0
    media_msg = {
        "message_id": 701,
        "date": 0,
        "photo": [{"file_id": "f1", "width": 1, "height": 1}],
        "caption": "просто подпись",
        "from": {"id": U1, "is_bot": False, "first_name": "Аня"},
        "chat": {"id": U1, "type": "private"},
    }
    await app._handle_private(media_msg, U1, {"id": U1}, edited=False, update_id=11)
    assert _poll(repo, U1)["comment_focus"] is None

    await p.handle_callback(
        "c-b", U1, U1, mid, f"yg:c:{tag}:0:1", msk(2026, 12, 22, 12, 6), update_id=12
    )
    assert _poll(repo, U1)["comment_focus"] == 0
    cmd_msg = {
        "message_id": 702,
        "date": 0,
        "text": " /help",
        "from": {"id": U1, "is_bot": False, "first_name": "Аня"},
        "chat": {"id": U1, "type": "private"},
    }
    await app._handle_private(cmd_msg, U1, {"id": U1}, edited=False, update_id=13)
    assert _poll(repo, U1)["comment_focus"] is None


# --- round 7 (G07-G15) ----------------------------------------------------


async def test_g4r7_migration_keeps_comment_focus_and_ctx(tmp_path):
    from commune_secretary import storage
    from commune_secretary.app import App
    from tests.test_s_release import MockLLM

    p, repo, api, clock, _src_, s = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await _answer_cb(p, repo, U1, 0, "d")
    # Пользователь открыл комментарий к поручению №2 (update_id=2), а текст №3
    # остался pending.
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_polls SET comment_focus=0, comment_context_update_id=2"
            " WHERE tg_user_id=?",
            (U1,),
        )
        c.execute(
            "INSERT INTO update_queue(update_id,payload,status,received_at)"
            " VALUES(3,?,'pending',?)",
            (
                json.dumps(
                    {
                        "update_id": 3,
                        "message": {
                            "message_id": 3,
                            "date": int(msk(2026, 12, 22, 12, 5).timestamp()),
                            "chat": {"id": U1, "type": "private"},
                            "from": {"id": U1, "is_bot": False, "first_name": "A"},
                            "text": "текст №3",
                        },
                    }
                ),
                "2026-12-22T09:05:00+00:00",
            ),
        )
    # Обычный повторный connect на актуальной схеме не должен сбрасывать фокус.
    storage.connect(s.db_path).close()
    row = repo.conn.execute(
        "SELECT comment_focus,comment_context_update_id FROM yougile_polls"
        " WHERE tg_user_id=? AND version=1",
        (U1,),
    ).fetchone()
    assert row["comment_focus"] == 0
    assert row["comment_context_update_id"] == 2
    app = App(s, repo, api, clock, MockLLM())
    app.yougile = p
    app._last_pending_retry = 0.0
    calls = []

    async def controller_text(*a, **kw):
        calls.append((a, kw))

    app.controller.handle_text = controller_text
    clock.set(msk(2026, 12, 22, 12, 5))
    assert await app._retry_pending_updates_once() == 1
    assert calls == []
    ans = repo.conn.execute(
        "SELECT comment FROM yougile_answers WHERE tg_user_id=? AND task_uuid='t1'",
        (U1,),
    ).fetchone()
    assert ans["comment"] == "текст №3"
    assert (
        repo.conn.execute("SELECT status FROM update_queue WHERE update_id=3").fetchone()["status"]
        == "done"
    )


async def test_g4r7_total_bool_zero_is_not_complete(tmp_path):
    import pytest as _pytest

    from commune_secretary.yougile.errors import SchemaMismatchError
    from tests.yougile.test_mcp_source import _SearchTasksTransport, _src

    text = json.dumps({"items": [], "totalItems": 0, "total": 0, "nextCursor": None})
    t = _SearchTasksTransport(
        {
            None: {
                "content": [{"type": "text", "text": text}],
                "structuredContent": {
                    "items": [],
                    "totalItems": 0,
                    "total": False,
                    "nextCursor": None,
                },
            }
        }
    )
    src = _src(t)
    src.initialize()
    with _pytest.raises(SchemaMismatchError):
        src.call_tool("search_tasks", {"boardId": src.config.tasks_board_uuid})
    res = src.list_open_tasks()
    assert res.complete is False
    assert res.items == []


async def test_g4r7_corrupt_plan_tick_does_not_raise(tmp_path):
    for i, bad in enumerate(("not-json", "", "[]", "{}")):
        d = tmp_path / str(i)
        d.mkdir()
        p, repo, api, clock, _src_, s = make_pilot(d)
        await p.tick(msk(2026, 12, 22, 12, 0))
        with repo.tx() as c:
            c.execute(
                "UPDATE yougile_cycles SET plan_json=? WHERE cycle_date='2026-12-22'",
                (bad,),
            )
        before = len(api.calls)
        await p.tick(msk(2026, 12, 22, 21, 30))
        assert len(api.calls) == before
        assert (
            repo.conn.execute(
                "SELECT summary_snapshot FROM yougile_cycles WHERE cycle_date='2026-12-22'"
            ).fetchone()["summary_snapshot"]
            is None
        )


async def test_g4r7_duplicate_saved_comment_not_returned_to_controller(tmp_path):
    import asyncio

    from commune_secretary.app import App
    from tests.test_s_release import MockLLM

    p, repo, api, clock, _src_, s = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await _answer_cb(p, repo, U1, 0, "d")
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_polls SET comment_focus=0, comment_context_update_id=40"
            " WHERE tg_user_id=?",
            (U1,),
        )
    app = App(s, repo, api, clock, MockLLM())
    app.yougile = p
    p.mode = "pilot"
    calls = []

    async def controller_text(user_id, chat_id, text, **kw):
        calls.append(text)

    app.controller.handle_text = controller_text
    update = {
        "update_id": 41,
        "message": {
            "message_id": 9,
            "date": int(msk(2026, 12, 22, 12, 5).timestamp()),
            "chat": {"id": U1, "type": "private"},
            "from": {"id": U1, "is_bot": False, "first_name": "A"},
            "text": "коммент",
        },
    }
    clock.set(msk(2026, 12, 22, 12, 5))
    app._enqueue(update)
    with repo.tx() as c:
        c.execute(
            "UPDATE update_queue SET received_at='2026-12-22T09:05:00+00:00' WHERE update_id=41"
        )
    original_send = api.edit_message_text

    async def cancel_after_commit(*a, **kw):
        raise asyncio.CancelledError()

    api.edit_message_text = cancel_after_commit
    try:
        try:
            await app.handle_update(update)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("ожидалась отмена send_message")
        saved = repo.conn.execute(
            "SELECT comment FROM yougile_answers WHERE tg_user_id=? AND comment='коммент'",
            (U1,),
        ).fetchone()
        assert saved is not None
        api.edit_message_text = original_send
        await app.handle_update(update)
    finally:
        api.edit_message_text = original_send
    assert calls == []
    n = repo.conn.execute(
        "SELECT COUNT(*) AS n FROM yougile_answers WHERE tg_user_id=? AND comment='коммент'",
        (U1,),
    ).fetchone()["n"]
    assert n == 1
    assert (
        repo.conn.execute("SELECT status FROM update_queue WHERE update_id=41").fetchone()["status"]
        == "done"
    )


async def test_g4r7_retry_uses_chain_and_blocks_newer_navigation(tmp_path):
    import asyncio

    from commune_secretary.app import App
    from tests.test_s_release import MockLLM

    p, repo, api, clock, _src_, s = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    with repo.tx() as c:
        c.execute(
            "INSERT INTO update_queue(update_id,payload,status,received_at)"
            " VALUES(501,?, 'pending',?)",
            (
                json.dumps(
                    {
                        "message": {
                            "message_id": 1,
                            "chat": {"id": U1, "type": "private"},
                            "from": {"id": U1},
                            "text": "A",
                        }
                    }
                ),
                "2026-12-22T09:00:00+00:00",
            ),
        )
    app = App(s, repo, api, clock, MockLLM())
    app.yougile = p
    order = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_handle(update):
        msg = update.get("message") or {}
        txt = msg.get("text")
        order.append(("start", txt))
        if txt == "A":
            entered.set()
            await release.wait()
        order.append(("end", txt))

    app.handle_update = fake_handle
    app._last_pending_retry = 0.0
    t = asyncio.create_task(app._retry_pending_updates_once())
    await asyncio.wait_for(entered.wait(), 2)
    b_task = app._schedule_update(
        {
            "message": {
                "message_id": 2,
                "chat": {"id": U1, "type": "private"},
                "from": {"id": U1},
                "text": "B",
            }
        }
    )
    await asyncio.sleep(0)
    assert order == [("start", "A")]
    release.set()
    await asyncio.wait_for(t, 2)
    await asyncio.wait_for(b_task, 2)
    assert order == [("start", "A"), ("end", "A"), ("start", "B"), ("end", "B")]


async def test_g4r7_stranger_private_text_not_pilot(tmp_path):
    from commune_secretary.app import App
    from tests.test_s_release import MockLLM

    p, repo, api, clock, _src_, s = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await p._freeze_summary(msk(2026, 12, 22, 21, 30))
    assert p._cycle_row()["summary_snapshot"]
    app = App(s, repo, api, clock, MockLLM())
    app.yougile = p
    stranger = {
        "message": {
            "chat": {"id": 9999, "type": "private"},
            "from": {"id": 9999},
            "text": "привет",
        }
    }
    participant = {
        "message": {"chat": {"id": U1, "type": "private"}, "from": {"id": U1}, "text": "привет"}
    }
    assert app._is_pilot_update(stranger) is False
    assert app._is_pilot_update(participant) is True
    payload = json.dumps(
        {
            "update_id": 600,
            "message": {
                "message_id": 600,
                "date": int(msk(2026, 12, 22, 23, 59, 59).timestamp()),
                "chat": {"id": 9999, "type": "private"},
                "from": {"id": 9999, "is_bot": False, "first_name": "S"},
                "text": "привет",
            },
        }
    )
    with repo.tx() as c:
        c.execute(
            "INSERT INTO update_queue(update_id,payload,status,received_at)"
            " VALUES(600,?,'pending',?)",
            (payload, "2026-12-22T20:59:59+00:00"),
        )
    called = []

    async def fake_handle_update(update):
        called.append(update.get("update_id"))

    app.handle_update = fake_handle_update
    app._last_pending_retry = 0.0
    clock.set(msk(2026, 12, 22, 23, 59, 59))
    await app.handle_scheduled(msk(2026, 12, 22, 23, 59, 59))
    assert called == []
    assert (
        repo.conn.execute("SELECT status FROM update_queue WHERE update_id=600").fetchone()[
            "status"
        ]
        == "pending"
    )
    sent = api.messages(s.target_chat_id, "sendRichMessage")
    assert sent, "готовая сводка должна быть опубликована в 23:59:59"


async def test_g4r7_recover_diag_failure_still_sets_retry_interval(tmp_path):
    from commune_secretary.app import App
    from tests.test_s_release import MockLLM

    p, repo, api, clock, _src_, s = make_pilot(tmp_path)
    app = App(s, repo, api, clock, MockLLM())
    app.yougile = p
    app._last_pending_retry = 0.0
    with repo.tx() as c:
        c.execute(
            "INSERT INTO update_queue(update_id,payload,status,attempts,received_at)"
            " VALUES(700,'{}','pending',3,?)",
            ("2026-12-22T09:00:00+00:00",),
        )

    async def failing_handler(update):
        app.repo.fail_update(700, "сбой обработки", app.MAX_UPDATE_ATTEMPTS)

    app.handle_update = failing_handler
    original_log = repo.log

    def failing_log(kind, *a, **kw):
        if kind == "updates_resumed":
            raise RuntimeError("diagnostic boom")
        return original_log(kind, *a, **kw)

    repo.log = failing_log
    try:
        await app.recover()
    finally:
        repo.log = original_log
    assert app._last_pending_retry > 0
    row = repo.conn.execute(
        "SELECT status,attempts FROM update_queue WHERE update_id=700"
    ).fetchone()
    assert row["attempts"] == 4
    assert row["status"] == "pending"


async def test_g4r7_closed_window_syncs_protocol_state(tmp_path):
    p, repo, api, clock, _src_, s = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    chat = getattr(s, "target_chat_id", None)
    thread = getattr(s, "target_thread_id", None)
    with repo.tx() as c:
        c.execute("UPDATE yougile_cycles SET protocol_state='ready' WHERE cycle_date='2026-12-22'")
        c.execute(
            "INSERT INTO yougile_delivery(action_key,cycle_date,kind,state,created_at,updated_at)"
            " VALUES(?, '2026-12-22','protocol','not_delivered',?,?)",
            (
                f"yougile:2026-12-22:protocol:{chat}:{thread}",
                "2026-12-22T09:01:00+00:00",
                "2026-12-22T09:01:00+00:00",
            ),
        )
    await p.tick(msk(2026, 12, 23, 12, 0, 1))
    row = repo.conn.execute(
        "SELECT protocol_state FROM yougile_cycles WHERE cycle_date='2026-12-22'"
    ).fetchone()
    assert row["protocol_state"] == "not_delivered"


async def test_g4r7_delivery_v1_v2_isolated(tmp_path):
    p, repo, api, clock, _src_, s = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    with repo.tx() as c:
        c.execute("UPDATE yougile_cycles SET plan_version=2 WHERE cycle_date='2026-12-22'")
        c.execute("UPDATE yougile_cycles SET plan_json=json_set(plan_json,'$.plan_version',2) WHERE cycle_date='2026-12-22'")
        c.execute("UPDATE yougile_polls SET state='not_delivered', message_id=NULL WHERE version=1")
        c.execute(
            "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,state,created_at,updated_at)"
            " SELECT cycle_date,tg_user_id,2,items_json,'prepared',created_at,updated_at"
            " FROM yougile_polls WHERE version=1"
        )
    before = len(api.calls)
    await p._send_polls(msk(2026, 12, 22, 12, 1))
    sent = [c for c in api.calls[before:] if c.method == "sendMessage"]
    assert len(sent) == 2
    for msg in sent:
        markup = json.dumps(msg.payload, ensure_ascii=False)
        assert ":v2" in markup or ":2:" in markup
    v2 = repo.conn.execute(
        "SELECT state FROM yougile_polls WHERE tg_user_id=? AND version=2", (U1,)
    ).fetchone()
    v1 = repo.conn.execute(
        "SELECT state,message_id FROM yougile_polls WHERE tg_user_id=? AND version=1", (U1,)
    ).fetchone()
    assert v2["state"] == "delivered"
    assert v1["state"] == "not_delivered" and v1["message_id"] is None
    with repo.tx() as c:
        c.execute("UPDATE yougile_polls SET state='delivered' WHERE version=1")
    before_r = len(api.calls)
    await p._send_reminders(msk(2026, 12, 22, 18, 0), set())
    reminders_sent = [c for c in api.calls[before_r:] if c.method == "sendMessage"]
    assert len(reminders_sent) == 2
    keys = [
        r["action_key"]
        for r in repo.conn.execute(
            "SELECT action_key FROM yougile_delivery WHERE kind='reminder'"
        ).fetchall()
    ]
    assert keys and all(":v2" in k for k in keys)
