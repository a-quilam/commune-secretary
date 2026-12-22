"""0.2.3: кнопка администрирования только в help и только у администратора."""

from __future__ import annotations

import pytest

from commune_secretary.domain import MembershipState
from tests.test_yougile_pilot import make_pilot, msk, task

ADMIN = 9000


def _rows(screen):
    return screen.reply_markup["inline_keyboard"]


def _flat(screen):
    return [b for row in _rows(screen) for b in row]


def _state(kind):
    return {"kind": kind, "index": 0, "revision": False, "comment_focus": None, "ctx": None}


@pytest.mark.parametrize("kind", ["menu", "list", "task", "comment"])
def test_am_only_on_help_and_never_elsewhere(tmp_path, kind):
    p, repo, *_ = make_pilot(tmp_path)
    now = p.clock.now()
    items = [{"task_uuid": "t1", "public_id": "T-1", "title": "T-1", "column_title": "В работе"}]
    screen = p._ui_screen_for_state(
        ADMIN,
        1,
        _state(kind),
        p._ui_tasks(items),
        {},
        now=now,
        plan_present=True,
        delivery_state="delivered",
    )
    assert all(b.get("callback_data") != "am" for b in _flat(screen))


def test_help_admin_layout_and_non_admin_layout(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    now = p.clock.now()
    admin_screen = p._ui_screen_for_state(
        ADMIN, 1, _state("help"), [], {}, now=now, plan_present=True, delivery_state="delivered"
    )
    rows = _rows(admin_screen)
    assert len(rows) == 2
    assert rows[0][0]["callback_data"] == "am"
    assert rows[0][0]["text"].startswith("⚙️")
    assert rows[1][0]["callback_data"].endswith(":m:221226:0:1")
    assert "Главное" in rows[1][0]["text"]
    # кнопка ровно одна и стоит непосредственно перед последней
    assert sum(1 for b in _flat(admin_screen) if b.get("callback_data") == "am") == 1

    user_screen = p._ui_screen_for_state(
        5101, 1, _state("help"), [], {}, now=now, plan_present=True, delivery_state="delivered"
    )
    assert all(b.get("callback_data") != "am" for b in _flat(user_screen))
    assert len(_rows(user_screen)) == 1


def test_help_available_without_frozen_plan(tmp_path):
    p, repo, *_ = make_pilot(tmp_path)
    now = p.clock.now()
    screen = p._ui_screen_for_state(
        ADMIN, 1, _state("help"), [], {}, now=now, plan_present=False, delivery_state=None
    )
    assert "Выбери статус поручения" in screen.text
    assert [b["callback_data"] for b in _flat(screen)][0] == "am"
    user_screen = p._ui_screen_for_state(
        5101, 1, _state("help"), [], {}, now=now, plan_present=False, delivery_state=None
    )
    assert "am" not in [b.get("callback_data") for b in _flat(user_screen)]


@pytest.mark.asyncio
async def test_restore_current_keeps_help_admin_keyboard(tmp_path):
    p, repo, api, clock, *_ = make_pilot(
        tmp_path,
        members=[
            (ADMIN, "Админ", MembershipState.ACTIVE.value),
            (5101, "Аня", MembershipState.ACTIVE.value),
        ],
    )
    await p.tick(msk(2026, 12, 22, 12, 0))
    ok = await p.show_start(ADMIN, msk(2026, 12, 22, 12, 5), view_kind="help")
    assert ok
    edits = api.messages(ADMIN, "editMessageText")
    assert edits
    assert edits[-1].payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "am"
    mid = int(edits[-1].payload["message_id"])
    assert await p.restore_current(ADMIN, msk(2026, 12, 22, 12, 6), message_id=mid)
    edits = api.messages(ADMIN, "editMessageText")
    rows = edits[-1].payload["reply_markup"]["inline_keyboard"]
    assert rows[-2][0]["callback_data"] == "am"
    assert rows[-1][0]["callback_data"].endswith(":m:221226:0:1")
    assert len(api.messages(ADMIN, "sendMessage")) == 1  # без дубля экрана


@pytest.mark.asyncio
async def test_023_whois_wrong_self_alias_revoked_answers_and_history_kept(tmp_path):
    import json

    from commune_secretary import yougile_whois
    from tests.test_yougile_pilot import FakeSource

    src = FakeSource(
        tasks=[
            task("t62", "RNDM-62", "АЛЯ", title="Заказать визитки"),
            task("t141", "RNDM-141", "Илья", title="Позвать Аню"),
        ]
    )
    p, repo, api, clock, src, settings = make_pilot(
        tmp_path,
        source=src,
        members=[
            (5101, "Аня", MembershipState.ACTIVE.value),
            (5102, "Илья", MembershipState.ACTIVE.value),
        ],
    )
    # У Ильи уже есть корректная привязка имени; она должна сохраниться.
    repo.conn.execute(
        "UPDATE members SET name_variants=? WHERE tg_user_id=5102",
        (json.dumps(["Илья", "Илюша"], ensure_ascii=False),),
    )
    repo.conn.commit()
    now = msk(2026, 12, 22, 12, 0)
    await p.tick(now)
    req = repo.conn.execute("SELECT * FROM yougile_whois_requests").fetchone()
    assert req["raw_name"] == "АЛЯ" and req["state"] == "open"

    # Воспроизводим ошибочный выбор Ильи в компактном WhoIs.
    res = yougile_whois._resolve(p, req, 5102, 5102, msk(2026, 12, 22, 14, 15))
    assert res == "resolved"
    await p.tick(msk(2026, 12, 22, 14, 16))
    old_v = int(p._cycle_row()["plan_version"])
    assert old_v >= 2
    variants = json.loads(
        repo.conn.execute("SELECT name_variants FROM members WHERE tg_user_id=5102").fetchone()[0]
    )
    assert "АЛЯ" in variants and "Илья" in variants and "Илюша" in variants

    # Илья отвечает по обеим парам в v+1, включая ошибочную RNDM-62.
    tag = p._cycle_tag()
    poll = repo.conn.execute(
        "SELECT * FROM yougile_polls WHERE tg_user_id=5102 AND version=?", (old_v,)
    ).fetchone()
    poll_items = json.loads(poll["items_json"])
    idx_by_uuid = {i["task_uuid"]: n for n, i in enumerate(poll_items)}
    assert set(idx_by_uuid) == {"t62", "t141"}
    mid = int(poll["active_message_id"] or poll["message_id"])
    await p.handle_callback(
        "c1",
        5102,
        5102,
        mid,
        f"yg:s:{tag}:{idx_by_uuid['t62']}:{old_v}:d",
        msk(2026, 12, 22, 14, 17),
        update_id=701,
    )
    # После автоперехода экран остаётся тем же; отвечаем и по второй карточке.
    mid = int(p._ui_poll_row(5102, old_v)["message_id"])
    await p.handle_callback(
        "c2",
        5102,
        5102,
        mid,
        f"yg:s:{tag}:{idx_by_uuid['t141']}:{old_v}:d",
        msk(2026, 12, 22, 14, 18),
        update_id=702,
    )
    ans = repo.conn.execute(
        "SELECT task_uuid,status,plan_version FROM yougile_answers"
        " WHERE tg_user_id=5102 AND cycle_date=? ORDER BY task_uuid",
        (p.cycle_date_str(),),
    ).fetchall()
    assert {(r["task_uuid"], r["status"]) for r in ans} == {("t62", "done"), ("t141", "done")}

    # Адресный отзыв: только «АЛЯ» удалена, остальные варианты и ответы целы.
    rv = yougile_whois.revoke_resolution(
        p,
        int(req["id"]),
        expected_chosen_id=5102,
        actor_id=9000,
        reason="owner-feedback-0.2.3-wrong-alias",
        now=msk(2026, 12, 22, 14, 20),
    )
    assert rv["status"] == "revoked" and rv["removed_alias"] is True
    req2 = repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE id=?", (int(req["id"]),)
    ).fetchone()
    assert req2["state"] == "open" and req2["resolution_user_id"] is None
    assert req2["reconcile_state"] == "pending"
    variants = json.loads(
        repo.conn.execute("SELECT name_variants FROM members WHERE tg_user_id=5102").fetchone()[0]
    )
    assert "АЛЯ" not in variants and {"Илья", "Илюша"} <= set(variants)
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) FROM event_log WHERE kind='yougile_whois_revoked'"
        ).fetchone()[0]
        == 1
    )
    old_rcpt = repo.conn.execute(
        "SELECT state,message_id FROM yougile_whois_recipients WHERE request_id=? AND user_id=5102",
        (int(req["id"]),),
    ).fetchone()
    assert old_rcpt["state"] == "closed" and old_rcpt["message_id"] is None

    # Старый callback WhoIs отвергается и не возвращает привязку.
    await p.handle_callback(
        "old",
        5102,
        5102,
        mid,
        yougile_whois.encode_wy(int(req["id"]), "pk", "5102"),
        msk(2026, 12, 22, 14, 21),
        update_id=703,
    )
    assert (
        repo.conn.execute(
            "SELECT resolution_user_id FROM yougile_whois_requests WHERE id=?", (int(req["id"]),)
        ).fetchone()[0]
        is None
    )

    # Штатный versioned reconciliation убирает RNDM-62, сохраняя RNDM-141 и его ответ.
    live = {t.uuid: t for t in src.tasks}
    prep = p._reconcile_prepare(
        msk(2026, 12, 22, 14, 22), live_tasks=live, reason="0.2.3-revoke-wrong-alias"
    )
    new_v = int(prep["payload"]["plan_version"])
    assert new_v == old_v + 1
    out = p.activate_reconciled_plan(prep, msk(2026, 12, 22, 14, 22))
    assert out["status"] in ("activated", "ok")
    plan = json.loads(p._cycle_row()["plan_json"])
    r62 = next(i for i in plan["items"] if i["task_uuid"] == "t62")
    r141 = next(i for i in plan["items"] if i["task_uuid"] == "t141")
    assert not [a for a in r62["assignments"] if a.get("delivery_eligible")]
    assert all(a.get("tg_user_id") != 5102 for a in r62["assignments"])
    assert [a["tg_user_id"] for a in r141["assignments"] if a.get("delivery_eligible")] == [5102]
    # 0.2.4: отозванная привязка не стирает исходное имя из будущей версии плана.
    r62_names = [p for p in r62.get("assignees", []) if p.get("raw_name")]
    assert r62_names and all(p.get("member_tg_id") is None for p in r62_names)
    assert any(p.get("raw_name") for p in r62_names)
    copied = repo.conn.execute(
        "SELECT task_uuid,status FROM yougile_answers WHERE cycle_date=? AND plan_version=?"
        " AND tg_user_id=5102 ORDER BY task_uuid",
        (p.cycle_date_str(), new_v),
    ).fetchall()
    assert [(r["task_uuid"], r["status"]) for r in copied] == [("t141", "done")]
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) FROM yougile_answers WHERE cycle_date=? AND plan_version=? AND task_uuid='t62'",
            (p.cycle_date_str(), new_v),
        ).fetchone()[0]
        == 0
    )
    # История старой версии плана сохранена, ошибочный ответ в ней остался.
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) FROM yougile_plan_versions WHERE cycle_date=? AND plan_version=?",
            (p.cycle_date_str(), old_v),
        ).fetchone()[0]
        == 1
    )
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) FROM yougile_answers WHERE cycle_date=? AND plan_version=? AND task_uuid='t62'",
            (p.cycle_date_str(), old_v),
        ).fetchone()[0]
        == 1
    )


@pytest.mark.asyncio
async def test_023_reissue_retires_old_keyboard_without_deleting_history(tmp_path):
    from commune_secretary import yougile_reissue
    from tests.test_yougile_pilot import U1, FakeSource

    p, repo, api, clock, src, settings = make_pilot(
        tmp_path, source=FakeSource(tasks=[task("t1", "T-1", "Аня")])
    )
    await p.tick(msk(2026, 12, 22, 12, 0))
    old_mid = int(repo.get_ui_owner(U1)["message_id"])
    before = len(api.calls)
    res = await yougile_reissue.reissue_current_cycle(p, msk(2026, 12, 22, 12, 10), "kb-check")
    assert any(r[0] == U1 and r[1] == "delivered" for r in res)
    calls = api.calls[before:]
    assert not [c for c in calls if c.method == "deleteMessage"]
    kb = [c for c in calls if c.method == "editMessageReplyMarkup"]
    assert kb and any(c.payload["message_id"] == old_mid for c in kb)
    assert all(
        c.payload.get("reply_markup") is None for c in kb if c.payload["message_id"] == old_mid
    )

    tag = p._cycle_tag()
    new_v = int(p._cycle_row()["plan_version"])
    calls_before = len(api.calls)
    await p.handle_callback(
        "old-kb",
        U1,
        U1,
        old_mid,
        f"yg:s:{tag}:0:{new_v}:d",
        msk(2026, 12, 22, 12, 11),
        update_id=8801,
    )
    calls = api.calls[calls_before:]
    answers = [c for c in calls if c.method == "answerCallbackQuery"]
    assert answers and "устарел" in answers[-1].payload.get("text", "").lower()
    assert not [
        c for c in calls if c.method == "editMessageText" and c.payload.get("message_id") == old_mid
    ]
    assert repo.conn.execute("SELECT COUNT(*) FROM yougile_answers").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_023_telegram_api_edit_reply_markup_payload():
    from commune_secretary.tg.api import BotApi

    api = object.__new__(BotApi)
    seen = {}

    async def fake_call(method, payload, *a, **kw):
        seen["method"] = method
        seen["payload"] = payload
        return {"ok": True}

    api.call = fake_call
    await api.edit_message_reply_markup(42, 77, None)
    assert seen == {
        "method": "editMessageReplyMarkup",
        "payload": {"chat_id": 42, "message_id": 77},
    }


@pytest.mark.asyncio
async def test_023_help_callback_without_plan_and_between_cycles(tmp_path):
    p, repo, api, clock, *_ = make_pilot(
        tmp_path,
        members=[
            (ADMIN, "Админ", MembershipState.ACTIVE.value),
            (5101, "Аня", MembershipState.ACTIVE.value),
        ],
    )
    now = msk(2026, 12, 22, 12, 5)
    assert await p.show_start(ADMIN, now, view_kind="menu")  # плана ещё нет
    mid = int(repo.get_ui_owner(ADMIN)["message_id"])
    tag = p._cycle_tag()
    # В том же цикле между окнами (понедельник) старая help-кнопка ведёт в help.
    before = len(api.calls)
    await p.handle_callback(
        "hb", ADMIN, ADMIN, mid, f"yg:h:{tag}:0:1", msk(2026, 12, 28, 12, 0), update_id=901
    )
    calls = api.calls[before:]
    edits = [c for c in calls if c.method == "editMessageText" and c.payload["chat_id"] == ADMIN]
    assert edits and "Выбери статус поручения" in edits[-1].payload["text"]
    rows = edits[-1].payload["reply_markup"]["inline_keyboard"]
    assert rows[-2][0]["callback_data"] == "am"
    assert "Главное" in rows[-1][0]["text"]
    assert not [c for c in calls if c.method == "sendMessage"]

    # У не-админа help есть, кнопки am нет.
    assert await p.show_start(5101, now, view_kind="menu")
    umid = int(repo.get_ui_owner(5101)["message_id"])
    before = len(api.calls)
    await p.handle_callback("hu", 5101, 5101, umid, f"yg:h:{tag}:0:1", now, update_id=902)
    uedit = [
        c
        for c in api.calls[before:]
        if c.method == "editMessageText" and c.payload["chat_id"] == 5101
    ]
    assert uedit
    flat = [b for r in uedit[-1].payload["reply_markup"]["inline_keyboard"] for b in r]
    assert all(b.get("callback_data") != "am" for b in flat)


@pytest.mark.asyncio
async def test_023_admin_back_between_cycles_stays_in_pilot_help(tmp_path):
    """Выход из админки вне окна не возвращает legacy «Твоих вопросов нет»."""
    from commune_secretary.app import App
    from commune_secretary.llm.mock import MockLLM
    from tests.fake_env import make_callback_update

    p, repo, api, clock, *_ = make_pilot(
        tmp_path, members=[(ADMIN, "Админ", MembershipState.ACTIVE.value)]
    )
    between = msk(2026, 12, 28, 12, 0)
    clock.set(between)
    assert await p.show_start(ADMIN, between, view_kind="help")
    mid = int(repo.get_ui_owner(ADMIN)["message_id"])
    app = App(p.settings, repo, p.api, p.clock, MockLLM())
    app.yougile = p
    await app.handle_update(
        make_callback_update("am", ADMIN, ADMIN, mid, update_id=950)
    )
    own = repo.get_ui_owner(ADMIN)
    admin_mid = int(own["message_id"])
    before = len(api.calls)
    await app.handle_update(
        make_callback_update("mn", ADMIN, ADMIN, admin_mid, update_id=951)
    )
    edits = [
        c
        for c in api.calls[before:]
        if c.method == "editMessageText" and c.payload["chat_id"] == ADMIN
    ]
    assert edits
    text = edits[-1].payload["text"]
    assert "Твоих вопросов нет" not in text
    rows = edits[-1].payload["reply_markup"]["inline_keyboard"]
    assert any(b.get("callback_data") == "am" for r in rows for b in r)


@pytest.mark.asyncio
async def test_023_revoke_flow_reconciles_and_reopens_targeted(tmp_path):
    import json

    from commune_secretary import yougile_whois
    from tests.test_yougile_pilot import FakeSource

    src = FakeSource(tasks=[task("t62", "RNDM-62", "АЛЯ", title="Заказать визитки")])
    p, repo, api, clock, src, settings = make_pilot(
        tmp_path,
        source=src,
        members=[
            (5101, "Аня", MembershipState.ACTIVE.value),
            (5102, "Илья", MembershipState.ACTIVE.value),
        ],
    )
    repo.conn.execute(
        "UPDATE members SET name_variants=? WHERE tg_user_id=5102",
        (json.dumps(["Илья"], ensure_ascii=False),),
    )
    repo.conn.commit()
    await p.tick(msk(2026, 12, 22, 12, 0))
    req = repo.conn.execute("SELECT * FROM yougile_whois_requests").fetchone()
    assert req["raw_name"] == "АЛЯ"
    assert yougile_whois._resolve(p, req, 5102, 5102, msk(2026, 12, 22, 14, 15)) == "resolved"
    await p.tick(msk(2026, 12, 22, 14, 16))
    old_v = int(p._cycle_row()["plan_version"])
    before_keys = {
        r["action_key"]
        for r in repo.conn.execute("SELECT action_key FROM yougile_delivery WHERE kind='whois'")
    }

    unauthorized = await yougile_whois.revoke_and_reconcile(
        p,
        int(req["id"]),
        expected_chosen_id=5102,
        actor_id=5101,
        reason="not-admin",
        now=msk(2026, 12, 22, 14, 19),
    )
    assert unauthorized["status"] == "forbidden"

    out = await yougile_whois.revoke_and_reconcile(
        p,
        int(req["id"]),
        expected_chosen_id=5102,
        actor_id=9000,
        reason="owner-feedback-0.2.3",
        now=msk(2026, 12, 22, 14, 20),
    )
    assert out["status"] == "revoked" and out.get("reconciled") is True
    assert int(out["plan_version"]) == old_v + 1
    live_req = repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE id=?", (int(req["id"]),)
    ).fetchone()
    assert live_req["state"] == "open" and int(live_req["reopen_round"]) == 1
    plan = json.loads(p._cycle_row()["plan_json"])
    r62 = next(i for i in plan["items"] if i["task_uuid"] == "t62")
    assert not [a for a in r62["assignments"] if a.get("delivery_eligible")]
    rcpt = {
        int(r["user_id"]): r["state"]
        for r in repo.conn.execute(
            "SELECT user_id,state FROM yougile_whois_recipients WHERE request_id=?",
            (int(req["id"]),),
        )
    }
    assert rcpt[5102] == "closed" and rcpt[5101] in ("waiting", "queued")

    upd = repo.conn.execute(
        "SELECT action_key,state FROM yougile_delivery WHERE cycle_date=? AND kind='survey_retire'"
        " AND tg_user_id=5102",
        (p.cycle_date_str(),),
    ).fetchone()
    assert upd is not None and upd["state"] == "prepared"
    await p.tick(msk(2026, 12, 22, 14, 21))
    assert (
        repo.conn.execute(
            "SELECT state FROM yougile_delivery WHERE action_key=?", (upd["action_key"],)
        ).fetchone()["state"]
        == "delivered"
    )
    scr = repo.conn.execute(
        "SELECT message_id FROM yougile_ui_screens WHERE cycle_date=? AND tg_user_id=5102 AND version=?",
        (p.cycle_date_str(), old_v + 1),
    ).fetchone()
    assert scr is not None and int(scr["message_id"]) == 1002
    plan_after, ver_after, tasks_after, _st, err_after = p._ui_plan_for(5102)
    assert plan_after is not None and err_after is None and ver_after == old_v + 1
    assert tasks_after == []
    fresh = [
        r
        for r in repo.conn.execute(
            "SELECT action_key,tg_user_id,state FROM yougile_delivery WHERE kind='whois'"
        )
        if r["action_key"] not in before_keys
    ]
    assert any(
        r["tg_user_id"] == 5101 and r["action_key"].endswith(":r1") and r["state"] == "delivered"
        for r in fresh
    )
    assert all(r["tg_user_id"] != 5102 for r in fresh)


@pytest.mark.asyncio
async def test_023_revoke_conflict_rejected_without_touching_variants(tmp_path):
    import json

    from commune_secretary import yougile_whois
    from tests.test_yougile_pilot import FakeSource

    src = FakeSource(tasks=[task("t62", "RNDM-62", "АЛИСА", title="Заказать визитки")])
    p, repo, *_ = make_pilot(
        tmp_path,
        source=src,
        members=[
            (5101, "Аня", MembershipState.ACTIVE.value),
            (5102, "Илья", MembershipState.ACTIVE.value),
        ],
    )
    await p.tick(msk(2026, 12, 22, 12, 0))
    req = repo.conn.execute("SELECT * FROM yougile_whois_requests").fetchone()
    assert req is not None
    repo.conn.execute(
        "UPDATE members SET name_variants=? WHERE tg_user_id=5102",
        (json.dumps(["Илья", "АЛИСА"], ensure_ascii=False),),
    )
    repo.conn.execute(
        "UPDATE yougile_whois_requests SET state='conflict', resolution_user_id=5102,"
        " resolved_by=5102 WHERE id=?",
        (int(req["id"]),),
    )
    repo.conn.commit()
    out = yougile_whois.revoke_resolution(
        p,
        int(req["id"]),
        expected_chosen_id=5102,
        actor_id=9000,
        reason="conflict-must-not-erase-preexisting-alias",
        now=msk(2026, 12, 22, 14, 20),
    )
    assert out["status"] == "not_resolved"
    row = repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE id=?", (int(req["id"]),)
    ).fetchone()
    assert row["state"] == "conflict" and int(row["resolution_user_id"]) == 5102
    variants = json.loads(
        repo.conn.execute("SELECT name_variants FROM members WHERE tg_user_id=5102").fetchone()[0]
    )
    assert variants == ["Илья", "АЛИСА"]


@pytest.mark.asyncio
async def test_023_revoke_keeps_durable_pending_when_source_fails_and_retries(tmp_path):
    import json

    from commune_secretary import yougile_whois
    from tests.test_yougile_pilot import FakeSource

    src = FakeSource(tasks=[task("t62", "RNDM-62", "АЛЯ", title="Заказать визитки")])
    p, repo, api, clock, src, settings = make_pilot(
        tmp_path,
        source=src,
        members=[
            (5101, "Аня", MembershipState.ACTIVE.value),
            (5102, "Илья", MembershipState.ACTIVE.value),
        ],
    )
    repo.conn.execute(
        "UPDATE members SET name_variants=? WHERE tg_user_id=5102",
        (json.dumps(["Илья"], ensure_ascii=False),),
    )
    repo.conn.commit()
    await p.tick(msk(2026, 12, 22, 12, 0))
    req = repo.conn.execute("SELECT * FROM yougile_whois_requests").fetchone()
    assert yougile_whois._resolve(p, req, 5102, 5102, msk(2026, 12, 22, 14, 15)) == "resolved"
    await p.tick(msk(2026, 12, 22, 14, 16))
    old_v = int(p._cycle_row()["plan_version"])
    src.error_tasks = True
    out = await yougile_whois.revoke_and_reconcile(
        p,
        int(req["id"]),
        expected_chosen_id=5102,
        actor_id=9000,
        reason="source-failure-retry",
        now=msk(2026, 12, 22, 14, 19),
    )
    assert out["status"] == "revoked" and out.get("reconcile", "").startswith("error:")
    row = repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE id=?", (int(req["id"]),)
    ).fetchone()
    assert row["state"] == "open" and row["reconcile_state"] == "pending"
    assert row["revoked_norm"] == "аля" and int(row["revoked_uid"]) == 5102
    assert int(p._cycle_row()["plan_version"]) == old_v
    src.error_tasks = False
    src.tasks = []  # на повторе карточка уже недоступна в источнике
    await p.tick(msk(2026, 12, 22, 14, 21))
    assert int(p._cycle_row()["plan_version"]) == old_v + 1
    row = repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE id=?", (int(req["id"]),)
    ).fetchone()
    assert row["reconcile_state"] == "done" and int(row["reconcile_version"]) == old_v + 1
    plan = json.loads(p._cycle_row()["plan_json"])
    r62 = next(i for i in plan["items"] if i["task_uuid"] == "t62")
    assert all(a.get("tg_user_id") != 5102 for a in r62["assignments"])
    assert not [a for a in r62["assignments"] if a.get("delivery_eligible")]
    assert all(int(r["tg_user_id"]) != 5102 for r in plan.get("ready_recipients", []))


@pytest.mark.asyncio
async def test_023_revoke_preexisting_alias_clears_live_assignment(tmp_path):
    import json

    from commune_secretary import yougile_whois
    from tests.test_yougile_pilot import FakeSource

    for n, legacy in enumerate(("", None)):
        base = tmp_path / f"case{n}"
        base.mkdir()
        src = FakeSource(tasks=[task("t62", "RNDM-62", "АЛЯ", title="Заказать визитки")])
        p, repo, *_ = make_pilot(
            base,
            source=src,
            members=[
                (5101, "Аня", MembershipState.ACTIVE.value),
                (5102, "Илья", MembershipState.ACTIVE.value),
            ],
        )
        repo.conn.execute(
            "UPDATE members SET name_variants=? WHERE tg_user_id=5102",
            (json.dumps(["Илья"], ensure_ascii=False),),
        )
        repo.conn.commit()
        await p.tick(msk(2026, 12, 22, 12, 0))
        req = repo.conn.execute("SELECT * FROM yougile_whois_requests").fetchone()
        # Вариант имени уже существовал до ответа: _resolve не добавляет alias.
        repo.conn.execute(
            "UPDATE members SET name_variants=? WHERE tg_user_id=5102",
            (json.dumps(["Илья", "Аля"], ensure_ascii=False),),
        )
        repo.conn.commit()
        assert (
            yougile_whois._resolve(p, req, 5102, 5102, msk(2026, 12, 22, 14, 15))
            == "resolved"
        )
        await p.tick(msk(2026, 12, 22, 14, 16))
        old_v = int(p._cycle_row()["plan_version"])
        if legacy is None:
            repo.conn.execute(
                "UPDATE yougile_whois_requests SET resolution_added_alias=NULL WHERE id=?",
                (int(req["id"]),),
            )
            repo.conn.commit()
        out = await yougile_whois.revoke_and_reconcile(
            p,
            int(req["id"]),
            expected_chosen_id=5102,
            actor_id=9000,
            reason="preexisting-alias-revoke",
            now=msk(2026, 12, 22, 14, 20),
        )
        assert out["status"] == "revoked" and out.get("reconciled") is True
        assert out.get("removed_alias") is False
        assert int(out["plan_version"]) == old_v + 1
        variants = json.loads(
            repo.conn.execute(
                "SELECT name_variants FROM members WHERE tg_user_id=5102"
            ).fetchone()[0]
        )
        assert "Аля" in variants
        plan = json.loads(p._cycle_row()["plan_json"])
        r62 = next(i for i in plan["items"] if i["task_uuid"] == "t62")
        assert all(a.get("tg_user_id") != 5102 for a in r62["assignments"])
        assert not [a for a in r62["assignments"] if a.get("delivery_eligible")]
        assert all(int(r["tg_user_id"]) != 5102 for r in plan.get("ready_recipients", []))


def test_023_maintenance_cli_serializes_backup_path(tmp_path, monkeypatch, capsys):
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from commune_secretary import yougile_maintenance as maint

    async def fake_run(settings, args):
        return {"backup": Path(tmp_path / "secretary.db.backup-x.db"), "result": {"status": "revoked"}}

    monkeypatch.setattr(maint.Settings, "from_env", classmethod(lambda cls: SimpleNamespace()))
    monkeypatch.setattr(maint, "_run", fake_run)
    maint.main(
        ["revoke-whois", "--request-id", "1", "--expected-chosen-id", "2", "--reason", "r"]
    )
    out = json.loads(capsys.readouterr().out)
    assert out["backup"] == str(tmp_path / "secretary.db.backup-x.db")
    assert out["result"]["status"] == "revoked"
