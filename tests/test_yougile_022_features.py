"""0.2.2 integration: canonical UI, PENDING rejection, compact WhoIs, reissue."""

from __future__ import annotations

import json

import pytest

from commune_secretary import yougile_reissue, yougile_whois
from tests.test_yougile_findings import NOON, _poll
from tests.test_yougile_pilot import U1, U2, FakeSource, make_pilot, msk, task


def callback(uid, mid, data, update_id):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "from": {"id": uid, "is_bot": False, "first_name": "A"},
            "message": {
                "message_id": mid,
                "date": 0,
                "chat": {"id": uid, "type": "private"},
            },
            "data": data,
        },
    }


@pytest.mark.asyncio
async def test_022_whois_compact_resolution_reconciles_and_delivers(tmp_path):
    from commune_secretary.app import App
    from commune_secretary.llm.mock import MockLLM

    src = FakeSource(
        tasks=[
            task("t1", "RNDM-1", "Аня"),
            task("t2", "RNDM-2", "Илья"),
        ]
    )
    p, repo, api, clock, src, settings = make_pilot(tmp_path, source=src)
    await p.tick(NOON)
    reqs = repo.conn.execute("SELECT * FROM yougile_whois_requests").fetchall()
    assert len(reqs) == 1 and reqs[0]["raw_name"] == "Илья"
    rcpts = repo.conn.execute(
        "SELECT * FROM yougile_whois_recipients ORDER BY user_id"
    ).fetchall()
    assert len(rcpts) == 3
    # Как минимум один получатель без своих поручений получил вопрос внизу чата.
    invited = [r for r in rcpts if r["state"] == "invited"]
    assert invited
    r0 = invited[0]
    mid = int(r0["message_id"])
    msg = [c for c in api.calls if c.method == "sendMessage" and c.payload["chat_id"] == r0["user_id"]][-1]
    assert msg.payload["text"] == "Кто такой «Илья»?"
    kb = msg.payload["reply_markup"]["inline_keyboard"]
    assert kb[-1][0]["text"] == "Не знаю / никого из списка"

    # Явный выбор Ани разрешает запрос и ставит reconciliation в очередь.
    data = yougile_whois.encode_wy(int(reqs[0]["id"]), "pk", str(U1))
    app = App(settings, repo, api, clock, MockLLM())
    app.yougile = p
    await app.handle_update(callback(int(r0["user_id"]), mid, data, 9001))
    req = repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE id=?", (int(reqs[0]["id"]),)
    ).fetchone()
    assert req["state"] == "resolved" and req["resolution_user_id"] == U1
    assert req["reconcile_state"] in ("pending", "done")
    row = repo.conn.execute(
        "SELECT name_variants FROM members WHERE tg_user_id=?", (U1,)
    ).fetchone()
    assert "Илья" in json.loads(row["name_variants"])
    await p.tick(msk(2026, 12, 22, 12, 5))
    req = repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE id=?", (int(reqs[0]["id"]),)
    ).fetchone()
    assert req["reconcile_state"] == "done"
    assert int(req["reconcile_version"]) >= 2
    poll2 = repo.conn.execute(
        "SELECT * FROM yougile_polls WHERE tg_user_id=? AND version=?", (U1, 2)
    ).fetchone()
    assert poll2 is not None and poll2["state"] == "delivered"
    assert "RNDM-2" in str(poll2["items_json"])


@pytest.mark.asyncio
async def test_022_reissue_once_and_preserves_progress(tmp_path):
    p, repo, api, clock, src, settings = make_pilot(
        tmp_path,
        source=FakeSource(tasks=[task("t1", "T-1", "Аня"), task("t2", "T-2", "Аня")]),
    )
    await p.tick(NOON)
    mid = int(_poll(p)["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback("c1", U1, U1, mid, f"yg:s:{tag}:0:1:d", NOON, update_id=101)
    before = len(api.messages(U1, "sendMessage"))
    now = msk(2026, 12, 22, 12, 10)
    res = await yougile_reissue.reissue_current_cycle(p, now, "test-event")
    assert [r[0] for r in res if r[1] == "delivered"] == [U1]
    assert len(api.messages(U1, "sendMessage")) == before + 1
    new_mid = res[0][2]
    assert new_mid != mid
    own = repo.get_ui_owner(U1)
    assert own["message_id"] == new_mid
    # Ответ сохранён: на первой задаче status done.
    ans = repo.conn.execute(
        "SELECT status FROM yougile_answers WHERE tg_user_id=? AND task_uuid='t1'", (U1,)
    ).fetchone()
    assert ans["status"] == "done"
    # Повтор того же события не дублирует.
    res2 = await yougile_reissue.reissue_current_cycle(p, now, "test-event")
    assert all(r[1] == "skipped" for r in res2 if r[0] == U1)
    assert len(api.messages(U1, "sendMessage")) == before + 1


@pytest.mark.asyncio
async def test_022_pending_reject_and_restore_does_not_admit(tmp_path):
    from commune_secretary.domain import MembershipState
    from tests.fake_env import mk_member

    p, repo, api, clock, src, settings = make_pilot(tmp_path)
    at = clock.now()
    repo.upsert_member(mk_member(7001, "Заявитель", "applicant"), at)
    repo.set_member_state(7001, MembershipState.PENDING, at)
    res = repo.reject_pending_member(7001, U1, at)
    assert res == "rejected"
    assert repo.get_member(7001).membership_state is MembershipState.ARCHIVED
    # Идемпотентность и запрет отклонять ACTIVE.
    assert repo.reject_pending_member(7001, U1, at) == "already_rejected"
    assert repo.reject_pending_member(U2, U1, at) == "active"
    # Восстановление — ровно PENDING, не ACTIVE.
    assert repo.restore_rejected_member(7001, U1, at) is True
    assert repo.get_member(7001).membership_state is MembershipState.PENDING
    # Повторный /start не выдаёт доступ.
    screen, is_main = await AppController(settings, repo, clock, p).handle_start(
        {"id": 7001, "first_name": "Заявитель", "username": "applicant"}, 7001
    )
    assert "допуск" in screen.text.lower() or "подтвержд" in screen.text.lower()
    assert repo.get_member(7001).membership_state is MembershipState.PENDING


def AppController(settings, repo, clock, p):
    from commune_secretary.app import App
    from commune_secretary.llm.mock import MockLLM

    return App(settings, repo, p.api, clock, MockLLM()).controller


@pytest.mark.asyncio
async def test_022_stale_legacy_lower_button_does_not_mutate_current_ui(tmp_path):
    from commune_secretary.app import App
    from commune_secretary.llm.mock import MockLLM

    p, repo, api, clock, src, settings = make_pilot(tmp_path)
    await p.tick(NOON)
    mid = int(_poll(p)["message_id"])
    app = App(settings, repo, api, clock, MockLLM())
    app.yougile = p
    calls_before = len(api.calls)
    stale = {
        "update_id": 9101,
        "callback_query": {
            "id": "stale-1",
            "from": {"id": U1, "is_bot": False, "first_name": "Аня"},
            "message": {
                "message_id": mid + 3,
                "date": 0,
                "chat": {"id": U1, "type": "private"},
            },
            "data": "mn",
        },
    }
    state_before = repo.get_ui_state(U1)
    await app.handle_update(stale)
    assert repo.get_ui_state(U1) == state_before
    assert repo.get_ui_owner(U1)["message_id"] == mid
    answers = [
        c
        for c in api.calls[calls_before:]
        if c.method == "answerCallbackQuery" and c.payload.get("callback_query_id") == "stale-1"
    ]
    assert answers and "устарели" in answers[-1].payload.get("text", "")
    # Сообщение выше актуального не редактировалось.
    edits_old = [
        c
        for c in api.calls[calls_before:]
        if c.method == "editMessageText" and c.payload.get("message_id") == mid + 3
    ]
    assert not edits_old


@pytest.mark.asyncio
async def test_022_all_answered_reissue_menu_and_restart_no_duplicate(tmp_path):
    p, repo, api, clock, src, settings = make_pilot(
        tmp_path,
        source=FakeSource(tasks=[task("t1", "T-1", "Аня")]),
    )
    await p.tick(NOON)
    mid = int(_poll(p)["message_id"])
    tag = p._cycle_tag()
    await p.handle_callback("c1", U1, U1, mid, f"yg:s:{tag}:0:1:d", NOON, update_id=101)
    res = await yougile_reissue.reissue_current_cycle(
        p, msk(2026, 12, 22, 12, 10), "all-answered"
    )
    row = [r for r in res if r[0] == U1][0]
    assert row[1] == "delivered"
    new_mid = row[2]
    sent = [c for c in api.calls if c.method == "sendMessage" and c.payload["chat_id"] == U1][-1]
    assert "Мои поручения" in json.dumps(sent.payload["reply_markup"], ensure_ascii=False)
    # Рестарт: prepared-записей нет, повторного send нет.
    p2 = type(p)(repo, api, settings, clock, source_factory=lambda: src)
    before = len(api.messages(U1, "sendMessage"))
    await p2.tick(msk(2026, 12, 22, 12, 11))
    assert len(api.messages(U1, "sendMessage")) == before
    assert repo.get_ui_owner(U1)["message_id"] == new_mid


@pytest.mark.asyncio
async def test_022_force_new_claims_ownership_and_distinct_events(tmp_path):
    p, repo, api, clock, src, settings = make_pilot(tmp_path)
    await p.tick(NOON)
    old_mid = int(_poll(p)["message_id"])
    assert await p.show_start(U1, msk(2026, 12, 22, 12, 8), force_new=True)
    own = repo.get_ui_owner(U1)
    assert own is not None
    assert own["message_id"] != old_mid and own["kind"] == "yougile:screen"
    # Ответ на новом экране принимается как актуальный.
    from commune_secretary.ui_owner import is_current

    assert is_current(repo, U1, int(own["message_id"]))
    k1 = yougile_reissue.reissue_key(p, 1, U1, "повторная рассылка")
    k2 = yougile_reissue.reissue_key(p, 1, U1, "другое событие")
    assert k1 != k2


@pytest.mark.asyncio
async def test_022_pending_reject_callback_via_app(tmp_path):
    from commune_secretary.app import App
    from commune_secretary.domain import MembershipState
    from commune_secretary.llm.mock import MockLLM
    from tests.fake_env import mk_member

    p, repo, api, clock, src, settings = make_pilot(
        tmp_path, extra_settings={"admin_user_id": U1}
    )
    at = clock.now()
    for uid, name in ((7001, "Первый"), (7002, "Второй")):
        repo.upsert_member(mk_member(uid, name, f"u{uid}"), at)
        repo.set_member_state(uid, MembershipState.PENDING, at)
    app = App(settings, repo, api, clock, MockLLM())
    app.yougile = p
    mid = 500
    repo.set_ui_state(U1, U1, mid, {"s": "pending_list", "page": 0})
    repo.claim_ui_owner(U1, U1, mid, "legacy:pending_list")
    await app.handle_update(callback(U1, mid, "at:7001", 9201))
    assert repo.get_member(7001).membership_state is MembershipState.ARCHIVED
    assert repo.get_member(7001) is not None
    assert repo.get_member(7002).membership_state is MembershipState.PENDING
    kb_text = json.dumps(
        [c.payload.get("reply_markup") for c in api.calls if c.method == "sendMessage"],
        ensure_ascii=False,
    )
    assert "@u7002" in kb_text and "@u7001" not in kb_text
    # Повторное нажатие безопасно, ACTIVE через старую кнопку не отклоняется.
    await app.handle_update(callback(U1, mid, "at:7001", 9202))
    assert repo.get_member(7001).membership_state is MembershipState.ARCHIVED
    await app.handle_update(callback(U1, mid, f"at:{U2}", 9203))
    assert repo.get_member(U2).membership_state is MembershipState.ACTIVE
