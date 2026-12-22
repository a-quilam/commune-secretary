"""Регрессии R01–R18. Только локальные БД, FakeClock, FakeApi и поддельный MCP."""

import asyncio
import json
import os
import sqlite3
from datetime import UTC
from unittest.mock import AsyncMock, MagicMock

import pytest

from commune_secretary.app import App
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect
from commune_secretary.yougile.errors import SchemaMismatchError
from commune_secretary.yougile.mcp_source import MCPSource
from commune_secretary.yougile.snapshots import content_sha256
from commune_secretary.yougile_pilot import YougilePilot, _validate_frozen_plan
from tests.test_yougile_pilot import U1, U2, FakeSource, make_pilot, msk, task

NOON = msk(2026, 12, 22, 12, 0)
DEADLINE = msk(2026, 12, 22, 21, 30)


def _poll(p, version=1):
    return p.repo.conn.execute(
        "SELECT * FROM yougile_polls WHERE cycle_date=? AND version=? AND tg_user_id=?",
        (p.cycle_date_str(), version, U1),
    ).fetchone()


def _answer(p):
    return p.repo.conn.execute("SELECT * FROM yougile_answers WHERE tg_user_id=?", (U1,)).fetchone()


async def _button(p, action, update_id, idx=0, when=NOON):
    data = f"yg:{action}:{p._cycle_tag()}:{idx}:1" + (":d" if action == "s" else "")
    await p.handle_callback(str(update_id), U1, U1, _poll(p)["message_id"], data, when, update_id)


async def _legacy_answer(tmp_path, source_id):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(NOON)
    with repo.tx() as c:
        c.execute(
            "INSERT INTO yougile_answers(cycle_date,plan_version,task_uuid,tg_user_id,status,"
            "answered_at,updated_at,source_update_id) VALUES('2026-12-22',1,'t1',?,'blocked',"
            "'2026-12-22T09:05:00+00:00','2026-12-22T09:15:00+00:00',?)",
            (U1, source_id),
        )
    connect(p.settings.db_path).close()
    return p


async def test_r01_migrated_status_rejects_replay_between_answer_and_last_change(tmp_path):
    p = await _legacy_answer(tmp_path, None)
    await _button(p, "s", 10, when=msk(2026, 12, 22, 12, 10))
    assert _answer(p)["status"] == "blocked"
    assert _answer(p)["status_updated_at"] == "2026-12-22T09:15:00+00:00"


async def test_r02_reconnect_after_comment_keeps_migrated_status_id(tmp_path):
    p = await _legacy_answer(tmp_path, 20)
    assert _answer(p)["status_update_id"] == 20
    await _button(p, "c", 21, when=msk(2026, 12, 22, 12, 16))
    assert await p.handle_text(U1, U1, "текст", msk(2026, 12, 22, 12, 17), 22)
    connect(p.settings.db_path).close()
    assert _answer(p)["status_update_id"] == 20
    assert _answer(p)["comment_update_id"] == 22
    assert _answer(p)["status_updated_at"] == "2026-12-22T09:15:00+00:00"


async def _two_tasks(tmp_path):
    src = FakeSource(tasks=[task("t1", "T-1", "Аня"), task("t2", "T-2", "Аня")])
    p, *_ = make_pilot(tmp_path, source=src)
    await p.tick(NOON)
    return p


async def test_r03_delayed_navigation_cannot_revert_newer_screen(tmp_path):
    p = await _two_tasks(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    edit = p.api.edit_message_text

    async def delayed_edit(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await edit(*args, **kwargs)

    p.api.edit_message_text = delayed_edit
    slow = asyncio.create_task(_button(p, "n", 101, 1))
    await entered.wait()
    try:
        await _button(p, "n", 102, 0)
    finally:
        release.set()
        await slow
    assert _poll(p)["focus_idx"] == 0
    assert _poll(p)["comment_context_update_id"] == 102
    assert "T-1" in p.api.last(U1, "editMessageText").payload["text"]


async def test_r04_fourth_stable_edit_preserves_latest_comment(tmp_path):
    p = await _two_tasks(tmp_path)
    await _button(p, "s", 1, 1)
    await _button(p, "s", 2, 0)
    edit = p.api.edit_message_text
    edits = []

    async def changing_edit(*args, **kwargs):
        edits.append(args[2])
        if len(edits) <= 3:
            await _button(p, "c", 100 + len(edits), len(edits) % 2)
        return await edit(*args, **kwargs)

    p.api.edit_message_text = changing_edit
    assert await p._refresh_poll_screen(U1, 1, 0, NOON, _poll(p)["message_id"], 100)
    assert len(edits) == 4 and "T-2" in edits[-1]
    assert _poll(p)["comment_focus"] == 1
    assert len(p.api.messages(U1, "sendMessage")) == 1


def _save_plan(p, plan, *, sign=True):
    if sign:
        plan["checksum"] = content_sha256({k: v for k, v in plan.items() if k != "checksum"})
    with p.repo.tx() as c:
        c.execute(
            "UPDATE yougile_cycles SET plan_version=?, plan_json=?, plan_checksum=? WHERE cycle_date=?",
            (plan["plan_version"], json.dumps(plan), plan["checksum"], p.cycle_date_str()),
        )


def _prepare_v2(p, *, activate=True):
    with p.repo.tx() as c:
        c.execute(
            "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,state,created_at,updated_at)"
            " SELECT cycle_date,tg_user_id,2,items_json,'prepared',created_at,updated_at"
            " FROM yougile_polls WHERE version=1"
        )
    if activate:
        plan = json.loads(p._cycle_row()["plan_json"])
        plan["plan_version"] = 2
        _save_plan(p, plan)


def _pending(p, when, *, group=False):
    update = {
        "update_id": 12,
        "message": {
            "message_id": 42,
            "chat": {"type": "supergroup", "id": -1} if group else {"type": "private", "id": U1},
            "from": {"id": U1},
            "text": "комментарий",
        },
    }
    with p.repo.tx() as c:
        c.execute(
            "INSERT INTO update_queue(update_id,payload,received_at) VALUES(12,?,?)",
            (json.dumps(update), when.astimezone(UTC).isoformat()),
        )
    return update


async def test_r05_pending_text_before_v2_delivery_neither_retries_nor_blocks_summary(tmp_path):
    p, repo, api, clock, _, s = make_pilot(tmp_path)
    await p.tick(NOON)
    update = _pending(p, msk(2026, 12, 22, 12, 3))
    _prepare_v2(p)
    await p.tick(msk(2026, 12, 22, 13, 0))
    assert _poll(p, 2)["state"] == "delivered"
    assert not p.is_timely_poll_update(update, repo.get_update_row(12)["received_at"])
    assert p.is_timely_poll_update(update, "2026-12-22T13:00:00+03:00")
    app = App(s, repo, api, clock, MockLLM())
    clock.set(DEADLINE)
    assert await app._retry_pending_updates_once() == 0
    await p.tick(DEADLINE)
    assert p._cycle_row()["summary_snapshot"]


async def test_r05_completion_time_bounds_text_and_callback_participation(tmp_path):
    p, repo, api, clock, *_ = make_pilot(tmp_path)
    send = api.send_message

    async def delayed_send(*args, **kwargs):
        clock.set(msk(2026, 12, 22, 12, 5))
        return await send(*args, **kwargs)

    api.send_message = delayed_send
    await p.tick(NOON)
    text = _pending(p, msk(2026, 12, 22, 12, 3))
    callback = {
        "callback_query": {
            "from": {"id": U1},
            "data": f"yg:s:{p._cycle_tag()}:0:1:d",
            "message": {
                "chat": {"type": "private", "id": U1},
                "message_id": _poll(p)["message_id"],
            },
        }
    }
    for update in (text, callback):
        assert not p.is_timely_poll_update(update, repo.get_update_row(12)["received_at"])
        assert p.is_timely_poll_update(update, "2026-12-22T09:05:00Z")
        assert not p.is_timely_poll_update(update, DEADLINE.isoformat())


async def test_r06_reconnect_after_v2_preparation_keeps_v1_delivery_separate(tmp_path):
    p, *_ = make_pilot(tmp_path)
    await p.tick(NOON)
    _prepare_v2(p)
    connect(p.settings.db_path).close()
    assert p._delivery_states() == {U1: "prepared", U2: "prepared"}
    assert p._delivery_states(1) == {U1: "delivered", U2: "delivered"}
    assert await p._send_polls(msk(2026, 12, 22, 13, 0)) == [U1, U2]


async def test_r06_future_polls_do_not_move_active_v1_reminders(tmp_path):
    p, *_ = make_pilot(tmp_path)
    await p.tick(NOON)
    await p.tick(msk(2026, 12, 22, 18, 0))
    _prepare_v2(p, activate=False)
    connect(p.settings.db_path).close()
    await p.tick(msk(2026, 12, 22, 18, 5))
    assert all(len(p.api.messages(uid, "sendMessage")) == 2 for uid in (U1, U2))


async def _legacy_v2(tmp_path):
    p, repo, *_ = make_pilot(tmp_path, mode="shadow")
    await p.tick(NOON)
    with repo.tx() as c:
        c.execute("UPDATE yougile_polls SET version=2")
    plan = json.loads(p._cycle_row()["plan_json"])
    plan["plan_version"] = 2
    _save_plan(p, plan)
    return p, p._poll_action_key("survey", U1, 1), p._poll_action_key("survey", U1, 2)


async def test_r06_legacy_key_targets_active_v2_even_when_v3_exists(tmp_path):
    p, old, new = await _legacy_v2(tmp_path)
    with p.repo.tx() as c:
        c.execute(
            "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,state,created_at,updated_at)"
            " SELECT cycle_date,tg_user_id,3,items_json,'prepared',created_at,updated_at"
            " FROM yougile_polls WHERE version=2"
        )
    connect(p.settings.db_path).close()
    keys = [r[0] for r in p.repo.conn.execute("SELECT action_key FROM yougile_delivery")]
    assert new in keys and old not in keys and not any(k.endswith(":v3") for k in keys)


async def test_r07_inflight_legacy_owner_can_finish_after_key_migration(tmp_path):
    p, old, new = await _legacy_v2(tmp_path)
    assert p._claim_action(old, NOON)
    connect(p.settings.db_path).close()
    p.recover(NOON)
    row = p.repo.conn.execute(
        "SELECT * FROM yougile_delivery WHERE action_key=?", (new,)
    ).fetchone()
    assert row["owner_pid"] == os.getpid() and row["state"] == "sending"
    p._finish_action(old, NOON, state="delivered", message_id=123)
    p.recover(NOON)
    row = p.repo.conn.execute(
        "SELECT * FROM yougile_delivery WHERE action_key=?", (new,)
    ).fetchone()
    assert row["state"] == "delivered" and row["message_id"] == 123 and row["owner_pid"] is None
    assert _poll(p, 2)["state"] == "delivered" and _poll(p, 2)["message_id"] == 123


async def test_r15_migration_keeps_later_of_conflicting_backoffs(tmp_path):
    p, old, new = await _legacy_v2(tmp_path)
    with p.repo.tx() as c:
        c.execute("UPDATE yougile_delivery SET not_before='2026-12-22T11:00:00+00:00'")
        c.execute(
            "INSERT INTO yougile_delivery(action_key,cycle_date,kind,tg_user_id,created_at,updated_at,not_before)"
            " SELECT ?,cycle_date,kind,tg_user_id,created_at,updated_at,'2026-12-22T09:05:00+00:00'"
            " FROM yougile_delivery WHERE action_key=?",
            (new, old),
        )
    connect(p.settings.db_path).close()
    assert not p._claim_action(new, msk(2026, 12, 22, 12, 6))
    assert p._claim_action(new, msk(2026, 12, 22, 14, 0))


@pytest.mark.parametrize("damage", ["drop-task", "zero-checksum", "counter", "missing-pair"])
async def test_r08_corrupt_plan_blocks_delivery_and_summary(tmp_path, damage):
    p, _, _, _, src, _ = make_pilot(tmp_path, mode="shadow")
    if damage == "missing-pair":
        src.tasks.append(task("t3", "T-3", "Аня"))
    await p.tick(NOON)
    plan = json.loads(p._cycle_row()["plan_json"])
    if damage == "drop-task":
        plan["items"].pop()
        plan["ready_recipients"].pop()
    elif damage == "zero-checksum":
        plan["checksum"] = "0" * 64
    elif damage == "counter":
        plan["counters"]["tasks_selected"] = 1
    else:
        plan["ready_recipients"][0]["items"].pop()
    _save_plan(p, plan, sign=damage in ("counter", "missing-pair"))
    assert _validate_frozen_plan(plan)
    p.mode = "pilot"
    assert not await p._send_polls(NOON)
    await p.tick(DEADLINE)
    assert p._cycle_row()["summary_snapshot"] is None
    assert p.repo.meta_get("yougile_summary_plan_corrupt:2026-12-22") == "1"


async def test_r09_missing_public_id_allows_both_polls_and_summary(tmp_path):
    src = FakeSource(tasks=[task("t1", None, "Аня"), task("t2", "T-2", "Боря")])
    p, *_ = make_pilot(tmp_path, source=src)
    await p.tick(NOON)
    assert p._delivery_states() == {U1: "delivered", U2: "delivered"}
    assert "Задача t1" in p.api.last(U1, "sendMessage").payload["text"]
    assert "YouGile:" not in p.api.last(U1, "sendMessage").payload["text"]
    await p.tick(DEADLINE)
    assert {r["task_uuid"] for r in json.loads(p._cycle_row()["summary_snapshot"])["rows"]} == {
        "t1",
        "t2",
    }


async def test_r10_bad_assignee_rejected_before_summary(tmp_path):
    p, *_ = make_pilot(tmp_path)
    await p.tick(NOON)
    plan = json.loads(p._cycle_row()["plan_json"])
    plan["items"][0]["assignees"] = [1]
    _save_plan(p, plan)
    await p.tick(DEADLINE)
    assert p._cycle_row()["summary_snapshot"] is None
    assert p.repo.meta_get("yougile_summary_plan_corrupt:2026-12-22") == "1"


@pytest.mark.parametrize("sse", [False, True])
def test_r11_raw_duplicate_structured_totals_never_complete(monkeypatch, sse):
    raw = b'{"result":{"structuredContent":{"items":[],"total":2,"total":0}}}'
    response = MagicMock(status=200)
    response.headers = {"Content-Type": "text/event-stream" if sse else "application/json"}
    response.read.return_value = b"data: " + raw + b"\n\n" if sse else raw
    response.__enter__.return_value = response
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: response)
    src = MCPSource(lambda: "fake")
    with pytest.raises(SchemaMismatchError, match="duplicate JSON key"):
        src.call_tool("search_tasks", {})
    page = src.list_open_tasks()
    assert not page.complete and page.errors


def test_r16_structured_error_message_cannot_classify_pagination(monkeypatch):
    src = MCPSource(lambda: "fake")
    result = {"structuredContent": {"error": "duplicate JSON key in task label"}}
    monkeypatch.setattr(src, "_rpc", lambda *a: result)
    with pytest.raises(SchemaMismatchError, match="task label"):
        src.call_tool("search_tasks", {})
    with pytest.raises(SchemaMismatchError, match="task label"):
        src.list_open_tasks()


async def _comment_update(tmp_path):
    p, repo, api, clock, _, s = make_pilot(tmp_path)
    await p.tick(NOON)
    await _button(p, "s", 10)
    await _button(p, "c", 11)
    clock.set(msk(2026, 12, 22, 12, 3))
    app = App(s, repo, api, clock, MockLLM())
    app.yougile = p
    return app, _pending(p, clock.now())


async def test_r12_replay_owns_committed_comment_after_cancel_version_change_and_restart(tmp_path):
    app, update = await _comment_update(tmp_path)
    p = app.yougile
    # 0.2.1: подтверждение — edit той же карточки, а не новое сообщение
    send = p.api.edit_message_text
    p.api.edit_message_text = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await app.handle_update(update)
    p.api.edit_message_text = send
    assert _answer(p)["comment_update_id"] == 12
    _prepare_v2(p)
    p.clock.set(msk(2026, 12, 22, 13, 0))
    await p.tick()
    assert _poll(p, 2)["state"] == "delivered"
    p.repo.conn.close()
    repo = Repo(connect(p.settings.db_path))
    restarted = App(p.settings, repo, p.api, p.clock, MockLLM())
    restarted.controller.handle_text = AsyncMock()
    assert await restarted._replay_pending_updates_sync() == 1
    restarted.controller.handle_text.assert_not_awaited()
    assert repo.get_update_row(12)["status"] == "done"
    assert repo.conn.execute("SELECT COUNT(*) FROM yougile_text_updates").fetchone()[0] == 1


async def test_r13_failed_queue_ack_can_retry_without_restart_or_duplicate_effect(tmp_path):
    app, update = await _comment_update(tmp_path)
    repo, p = app.repo, app.yougile
    finish = repo.finish_update
    repo.finish_update = MagicMock(side_effect=sqlite3.OperationalError("ACK"))
    await app._schedule_update(update)
    repo.finish_update = finish
    assert _answer(p)["comment_update_id"] == 12
    assert repo.get_update_row(12)["status"] == "pending"
    p.clock.set(DEADLINE)
    await p._freeze_summary(DEADLINE)
    assert not p._cycle_row()["summary_snapshot"]
    app.controller.handle_text = AsyncMock()
    assert await app._retry_pending_updates_once() == 1
    assert repo.get_update_row(12)["status"] == "done"
    app.controller.handle_text.assert_not_awaited()
    assert len(p.api.messages(U1, "sendMessage")) == 1  # один экран опроса, без лишних сообщений
    await p._freeze_summary(DEADLINE)
    assert "комментарий" in p._cycle_row()["summary_snapshot"]


@pytest.mark.parametrize("previous_frozen", [False, True])
async def test_r14_previous_week_group_pending_never_redirects_summary(tmp_path, previous_frozen):
    p, repo, _, clock, *_ = make_pilot(tmp_path, extra_settings={"yougile_recurring": True})
    await p.tick(NOON)
    if previous_frozen:
        await p.tick(DEADLINE)
    previous = p._cycle_row()["summary_snapshot"]
    _pending(p, msk(2026, 12, 22, 12, 3), group=True)
    clock.set(msk(2026, 12, 29, 12, 0))
    await p.tick()
    clock.set(msk(2026, 12, 29, 21, 30))
    await p.tick()
    assert p.cycle_date_str() == "2026-12-29"
    assert p._cycle_row()["summary_snapshot"]
    assert (
        repo.conn.execute(
            "SELECT summary_snapshot FROM yougile_cycles WHERE cycle_date='2026-12-22'"
        ).fetchone()[0]
        == previous
    )


@pytest.mark.parametrize("empty", ["", None])
async def test_r17_shadow_diagnoses_empty_frozen_plan_at_deadline(tmp_path, empty):
    p, repo, *_ = make_pilot(tmp_path, mode="shadow")
    await p.tick(NOON)
    with repo.tx() as c:
        c.execute("UPDATE yougile_cycles SET plan_json=?", (empty,))
    await p.tick(DEADLINE)
    assert not p._cycle_row()["summary_snapshot"]
    assert repo.meta_get("yougile_summary_plan_corrupt:2026-12-22") == "1"


async def test_r17_shadow_protocol_independent_of_missing_b_plan(tmp_path):
    p, *_ = make_pilot(tmp_path, mode="shadow")
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["plan_json"] is None
    assert p._cycle_row()["protocol_state"] == "shadow_ready"
    assert not p.api.calls


@pytest.mark.parametrize("operation", ["recover", "status"])
async def test_r18_recurring_current_week_before_first_tick(tmp_path, operation):
    p, repo, api, clock, _, s = make_pilot(tmp_path, extra_settings={"yougile_recurring": True})
    clock.set(msk(2026, 12, 29, 12, 0))
    await p.tick()
    with repo.tx() as c:
        c.execute("UPDATE yougile_delivery SET state='sending', owner_pid=NULL")
    fresh = YougilePilot(repo, api, s, clock)
    if operation == "recover":
        fresh.recover()
        assert fresh._delivery_states() == {U1: "delivery_unknown", U2: "delivery_unknown"}
    else:
        status = fresh.status()
        assert status["cycle_present"] and status["pilot_date"] == "2026-12-29"
    assert fresh.cycle_date_str() == "2026-12-29"
