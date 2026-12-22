"""N01–N13 — независимая ревизия a71ab95. Только локальные имитации."""

import asyncio
import json
import os
import sqlite3
from datetime import UTC, timedelta
from unittest.mock import MagicMock

import pytest

from commune_secretary.app import App
from commune_secretary.llm.mock import MockLLM
from commune_secretary.storage import Repo, connect, parse_iso
from commune_secretary.yougile.mcp_source import MCPSource
from tests.fake_env import TelegramError, make_callback_update
from tests.test_yougile_findings import (
    DEADLINE,
    NOON,
    _answer,
    _button,
    _legacy_v2,
    _pending,
    _poll,
    _prepare_v2,
    _save_plan,
    _two_tasks,
)
from tests.test_yougile_pilot import U1, U2, FakeSource, make_pilot, msk, task


def _app(p, *, restart=False):
    repo = Repo(connect(p.settings.db_path)) if restart else p.repo
    app = App(p.settings, repo, p.api, p.clock, MockLLM())
    if not restart:
        app.yougile = p
    return app


def _callback(p, uid=101, action="s", idx=0, mid=None):
    data = f"yg:{action}:{p._cycle_tag()}:{idx}:1" + (":d" if action == "s" else "")
    return make_callback_update(data, U1, U1, mid or _poll(p)["message_id"], update_id=uid)


def _queue(p, update, when=NOON):
    with p.repo.tx() as c:
        c.execute(
            "INSERT INTO update_queue(update_id,payload,received_at) VALUES(?,?,?)",
            (update["update_id"], json.dumps(update), when.astimezone(UTC).isoformat()),
        )
    return update


@pytest.mark.parametrize("restart", [False, True])
async def test_n01_ack_retry_never_reinterprets_private_text(tmp_path, restart):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(NOON)
    app = _app(p)
    finish = repo.finish_update
    repo.finish_update = MagicMock(side_effect=sqlite3.OperationalError("ACK"))
    await app.handle_update(_pending(p, NOON))
    repo.finish_update = finish
    assert repo.get_update_row(12)["status"] == "pending"
    repo.set_ui_state(U1, U1, 456, {"s": "mn"})
    repo.claim_ui_owner(U1, U1, 456, "legacy:mn")
    await app.handle_update(make_callback_update("enme", U1, U1, 456, update_id=13))
    assert repo.get_ui_state(U1)["screen"]["s"] == "name"
    if restart:
        await _app(p, restart=True)._replay_pending_updates_sync()
    else:
        await app._retry_pending_updates_once()
    assert repo.get_member(U1).display_name == "Аня"
    assert repo.get_ui_state(U1)["screen"]["s"] == "name"
    assert repo.get_update_row(12)["status"] == "done"


@pytest.mark.parametrize("path", ["retry", "restart", "live"])
async def test_n02_callback_queued_during_send_survives_completion(tmp_path, path):
    p, repo, api, clock, *_ = make_pilot(tmp_path)
    app = _app(p)
    send = api.send_message

    async def delayed(tid, *args, **kwargs):
        msg = await send(tid, *args, **kwargs)
        if tid == U1:
            clock.set(NOON + timedelta(seconds=1))
            update = _callback(p, mid=msg["message_id"])
            if path == "live":
                await app.handle_update_nowait(update)
                await app.drain()
            else:
                _queue(p, update, clock.now())
            clock.set(NOON + timedelta(seconds=2))
        return msg

    api.send_message = delayed
    await p.tick(NOON)
    await p._freeze_summary(DEADLINE)
    assert p._cycle_row()["summary_snapshot"] is None
    if path == "restart":
        assert await _app(p, restart=True)._replay_pending_updates_sync() == 1
    else:
        assert await app._retry_pending_updates_once() == 1
    assert repo.get_update_row(101)["status"] == "done"
    assert _answer(p)["status_update_id"] == 101


@pytest.mark.parametrize("newer", [False, True, "cancel-handoff"])
async def test_n03_cancelled_navigation_converges_on_latest_focus(tmp_path, newer):
    p = await _two_tasks(tmp_path)
    app = _app(p)
    edit = p.api.edit_message_text
    started = asyncio.Event()

    async def interrupted(*a, **kw):
        if not started.is_set():
            started.set()
            await asyncio.Event().wait()
        if newer == "cancel-handoff":
            raise asyncio.CancelledError
        return await edit(*a, **kw)

    p.api.edit_message_text = interrupted
    # 0.2.1: прежняя навигация n удалена; берём открытие карточки o
    nav = _queue(p, _callback(p, action="o", idx=int(not newer)))
    slow = asyncio.create_task(app.handle_update(nav))
    await started.wait()
    if newer:
        await app.handle_update(_queue(p, _callback(p, 102, "o", 1)))
    slow.cancel()
    with pytest.raises(asyncio.CancelledError):
        await slow
    p.api.edit_message_text = edit
    assert _poll(p)["focus_idx"] == 1
    assert await _app(p, restart=True)._replay_pending_updates_sync() == 1
    assert p.repo.get_update_row(101)["status"] == "done"
    assert _poll(p)["comment_context_update_id"] == (102 if newer else 101)
    assert not _poll(p)["refresh_pending"]
    assert "T-2" in p.api.last(U1).payload["text"]


async def test_n04_old_private_replay_does_not_change_this_weeks_poll(tmp_path):
    p, _, _, clock, *_ = make_pilot(tmp_path, extra_settings={"yougile_recurring": True})
    await p.tick(NOON)
    _pending(p, NOON)
    clock.set(NOON + timedelta(days=7))
    await p.tick()
    before = dict(_poll(p))
    clock.set(clock.now() + timedelta(minutes=5))
    assert await _app(p, restart=True)._replay_pending_updates_sync() == 1
    assert dict(_poll(p)) == before


def _ledger(p, key):
    return p.repo.conn.execute(
        "SELECT * FROM yougile_delivery WHERE action_key=?", (key,)
    ).fetchone()


async def test_n05_v2_delivery_predates_active_v3_without_v1(tmp_path):
    p, *_ = make_pilot(tmp_path)
    await p.tick(NOON)
    later = "2026-12-22T09:10:00+00:00"
    with p.repo.tx() as c:
        c.execute("UPDATE yougile_polls SET version=2")
        c.execute(
            "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,created_at,updated_at)"
            " SELECT cycle_date,tg_user_id,3,items_json,?,? FROM yougile_polls WHERE version=2",
            (later, later),
        )
    _save_plan(p, {**json.loads(p._cycle_row()["plan_json"]), "plan_version": 3})
    connect(p.settings.db_path).close()
    assert p._delivery_states() == {U1: "prepared", U2: "prepared"}
    assert _ledger(p, p._poll_action_key("survey", U1, 2))["state"] == "delivered"
    assert await p._send_polls(NOON + timedelta(hours=1)) == [U1, U2]


async def test_n06_old_binary_can_finish_with_original_key(tmp_path):
    p, old, new = await _legacy_v2(tmp_path)
    # SQL владельца 9f7ac72: он не знает о claimed_key и ищет только action_key.
    with p.repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='sending',attempts=1,owner_pid=? WHERE action_key=?",
            (os.getpid(), old),
        )
        c.execute("UPDATE yougile_polls SET state='sending' WHERE tg_user_id=?", (U1,))
    connect(p.settings.db_path).close()
    connect(p.settings.db_path).close()
    p.recover(NOON)
    assert p.status()["actions"]["survey:sending"] == 1
    assert not p._claim_action(new, NOON)
    with p.repo.tx() as c:
        assert c.execute("SELECT kind FROM yougile_delivery WHERE action_key=?", (old,)).fetchone()
        assert (
            c.execute(
                "UPDATE yougile_delivery SET state='delivered',message_id=123,sent_at=?,"
                " owner_pid=NULL,updated_at=? WHERE action_key=? AND state='sending'",
                (NOON.isoformat(), NOON.isoformat(), old),
            ).rowcount
            == 1
        )
    p.recover(NOON)
    assert _ledger(p, new)["state"] == _poll(p, 2)["state"] == "delivered"
    assert _ledger(p, new)["message_id"] == _poll(p, 2)["message_id"] == 123
    assert _ledger(p, old) is None
    assert not p._claim_action(new, NOON)


@pytest.mark.parametrize("damage", ["swap", "empty", "malformed", "title", "duplicate"])
async def test_n07_corrupt_payload_blocked_before_claim_and_summary(tmp_path, damage):
    p, repo, api, *_ = make_pilot(tmp_path, mode="shadow")
    await p.tick(NOON)
    other = repo.conn.execute(
        "SELECT items_json FROM yougile_polls WHERE tg_user_id=?", (U2,)
    ).fetchone()[0]
    changed = json.loads(_poll(p)["items_json"])
    changed[0]["title"] = "подмена"
    raw = {
        "swap": other,
        "empty": "[]",
        "malformed": "[",
        "title": json.dumps(changed),
        "duplicate": _poll(p)["items_json"].replace("[{", '[{"task_uuid":"t2",'),
    }[damage]
    with repo.tx() as c:
        c.execute("UPDATE yougile_polls SET items_json=? WHERE tg_user_id=?", (raw, U1))
    p.mode = "pilot"
    await p.tick(NOON)
    assert not api.messages(U1)
    assert _poll(p)["state"] == "prepared"
    assert _ledger(p, p._poll_action_key("survey", U1, 1))["attempts"] == 0
    await p.tick(DEADLINE)
    assert not p._cycle_row()["summary_snapshot"]
    assert repo.meta_get("yougile_summary_plan_corrupt:2026-12-22") == "1"


async def test_n07_payload_swapped_after_delivery_cannot_receive_answers(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    await p.tick(NOON)
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_polls SET items_json=(SELECT items_json FROM yougile_polls"
            " WHERE tg_user_id=?) WHERE tg_user_id=?",
            (U2, U1),
        )
    await _button(p, "s", 10)
    assert _answer(p) is None


@pytest.mark.parametrize("reminder", [False, True])
async def test_n08_activation_during_batch_stops_obsolete_sends(tmp_path, reminder):
    p, _, api, *_ = make_pilot(tmp_path)
    if reminder:
        await p.tick(NOON)
    send = api.send_message

    async def activate(*a, **kw):
        msg = await send(*a, **kw)
        if a[0] == U1:
            _prepare_v2(p)
        return msg

    api.send_message = activate
    await p.tick(NOON + timedelta(hours=6 if reminder else 0))
    assert len(api.messages(U2, "sendMessage")) == int(reminder)
    assert p._delivery_states() == {U1: "prepared", U2: "prepared"}
    assert _poll(p)["state"] == "delivered"


@pytest.mark.parametrize(
    "texts",
    [
        ['{"items":[],"total":2}', '{"items":[],"total":0}'],
        ['{"items":[],"totalItems":0}', '{"items":[],"total":2}'],
        ["Описание", '{"items":[],"total":2}'],
    ],
)
def test_n09_conflicting_json_text_blocks_cannot_fall_back_to_structured(texts):
    src = MCPSource(lambda: "fake")
    result = {
        "content": [{"type": "text", "text": t} for t in texts],
        "structuredContent": {"items": [], "total": 0},
    }
    src._rpc = lambda *a: result
    page = src.list_open_tasks()
    assert not page.complete and page.errors


def test_n09_single_json_document_split_over_blocks_is_still_valid():
    src = MCPSource(lambda: "fake")
    src._rpc = lambda *a: {
        "content": [{"type": "text", "text": t} for t in ['{"items":[],', '"total":0}']]
    }
    page = src.list_open_tasks()
    assert page.complete and page.total == 0 and not page.errors


async def test_n10_unknown_delivery_uses_attempt_time_not_preparation(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(NOON)
    _prepare_v2(p)
    with repo.tx() as c:
        c.execute("UPDATE yougile_polls SET created_at='2026-12-22T09:02:00Z' WHERE version=2")
    update = _pending(p, NOON + timedelta(minutes=3))
    api.fail("sendMessage", TelegramError(500, "unknown"))
    await p.tick(NOON + timedelta(hours=1))
    assert _poll(p, 2)["state"] == "delivery_unknown"
    assert not p.is_timely_poll_update(update, repo.get_update_row(12)["received_at"])
    assert p.is_timely_poll_update(update, "2026-12-22T10:00:00Z")
    await p.tick(DEADLINE)
    assert p._cycle_row()["summary_snapshot"]


@pytest.mark.parametrize("case", ["edited", "wrong-message", "negative", "too-large"])
async def test_n11_rejected_updates_do_not_block_summary(tmp_path, case):
    p, *_ = make_pilot(tmp_path)
    await p.tick(NOON)
    if case == "edited":
        update = _pending(p, NOON)
        update["edited_message"] = update.pop("message")
        with p.repo.tx() as c:
            c.execute("UPDATE update_queue SET payload=?", (json.dumps(update),))
    else:
        update = _queue(
            p,
            _callback(
                p,
                mid=99 if case == "wrong-message" else None,
                idx={"negative": -1, "too-large": 1}.get(case, 0),
            ),
        )
    assert not p.is_timely_poll_update(update, NOON.isoformat())
    assert await _app(p)._retry_pending_updates_once() == 0
    await p.tick(DEADLINE)
    assert p._cycle_row()["summary_snapshot"]


@pytest.mark.parametrize("legacy", [False, True])
async def test_n12_inflight_429_cannot_shorten_merged_delay(tmp_path, legacy):
    p, old, new = await _legacy_v2(tmp_path)
    assert p._claim_action(old, NOON)
    with p.repo.tx() as c:
        c.execute(
            "INSERT INTO yougile_delivery(action_key,cycle_date,kind,tg_user_id,created_at,updated_at,not_before)"
            " SELECT ?,cycle_date,kind,tg_user_id,created_at,updated_at,'2026-12-22T11:00:00+00:00'"
            " FROM yougile_delivery WHERE action_key=?",
            (new, old),
        )
    connect(p.settings.db_path).close()
    if legacy:
        with p.repo.tx() as c:
            c.execute(
                "UPDATE yougile_delivery SET state='prepared',not_before='2026-12-22T09:00:30Z',"
                " owner_pid=NULL WHERE action_key=? AND state='sending'",
                (old,),
            )
    else:
        assert (
            p._retry_or_fail(old, NOON, TelegramError(429, "retry_after=30"), DEADLINE) == "retry"
        )
    assert _ledger(p, old) is None
    assert parse_iso(_ledger(p, new)["not_before"]) == NOON + timedelta(hours=2)
    assert not p._claim_action(new, NOON + timedelta(minutes=1))
    assert p._claim_action(new, NOON + timedelta(hours=2))


async def test_n13_checksum_alone_prevents_replacement(tmp_path):
    src = FakeSource(tasks=[task("t1", "T-1")])
    p, repo, *_ = make_pilot(tmp_path, source=src)
    await p.tick(NOON)
    checksum = p._cycle_row()["plan_checksum"]
    assert checksum and not _poll(p)
    with repo.tx() as c:
        c.execute("UPDATE yougile_cycles SET plan_json=NULL,plan_frozen_at=NULL")
    src.tasks = [task("t2", "T-2", "Аня")]
    await p.tick(msk(2026, 12, 22, 12, 5))
    assert p._cycle_row()["plan_checksum"] == checksum
    assert not _poll(p)
    assert json.loads(p._cycle_row()["protocol_meta"])["plan_error"] == "CORRUPTED_PLAN"
