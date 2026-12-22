"""0.2.1: единый UI, назначения и версионное согласование плана."""

from __future__ import annotations

import json
from datetime import UTC

import pytest

from commune_secretary.app import App
from commune_secretary.llm.mock import MockLLM
from commune_secretary.surveys.assignments import Member, resolve
from tests.fake_env import make_callback_update
from tests.test_yougile_findings import NOON, _poll, _save_plan
from tests.test_yougile_pilot import U1, U2, FakeSource, make_pilot, msk, task


def _app(p):
    app = App(p.settings, p.repo, p.api, p.clock, MockLLM())
    app.yougile = p
    return app


def _cb(p, uid, action, idx=0, *, version=1, code=None, update_id=100):
    data = f"yg:{action}:{p._cycle_tag()}:{idx}:{version}"
    if code:
        data += f":{code}"
    return make_callback_update(
        data, uid, uid, _poll(p)["message_id"], update_id=update_id
    )


@pytest.mark.asyncio
async def test_021_ui_two_tasks_no_pages_auto_next_and_menu(tmp_path):
    p, repo, api, *_ = make_pilot(
        tmp_path,
        source=FakeSource(
            tasks=[task("t1", "T-1", "Аня"), task("t2", "T-2", "Аня")]
        ),
    )
    await p.tick(NOON)
    assert len(api.messages(U1, "sendMessage")) == 1
    first = api.messages(U1, "sendMessage")[0].payload
    assert "Поручение 1 из 2" in first["text"]
    assert first["parse_mode"] == "HTML" and first["disable_web_page_preview"] is True
    assert "Назад" not in json.dumps(first["reply_markup"], ensure_ascii=False)
    assert "Вперёд" not in json.dumps(first["reply_markup"], ensure_ascii=False)
    tag = p._cycle_tag()
    poll = _poll(p)
    mid = poll["message_id"]

    await p.handle_callback("c1", U1, U1, mid, f"yg:s:{tag}:0:1:d", NOON, update_id=101)
    screen2 = api.calls[-1].payload
    assert screen2["text"].startswith("Поручение 2 из 2")
    assert "T-2" in screen2["text"]
    assert api.calls[-1].method == "editMessageText"

    await p.handle_callback("c2", U1, U1, mid, f"yg:s:{tag}:1:1:w", NOON, update_id=102)
    menu = api.calls[-1].payload["text"]
    assert "На все поручения отвечено (2 из 2)." in menu
    kb = json.dumps(api.calls[-1].payload["reply_markup"], ensure_ascii=False)
    assert "Мои поручения · 2" in kb
    assert "Назад" not in kb and "Вперёд" not in kb
    assert len(api.messages(U1, "sendMessage")) == 1


@pytest.mark.asyncio
async def test_021_comment_before_status_persists_and_restart(tmp_path):
    p, repo, api, clock, src, settings = make_pilot(
        tmp_path,
        source=FakeSource(tasks=[task("t1", "T-1", "Аня"), task("t2", "T-2", "Аня")]),
    )
    await p.tick(NOON)
    tag = p._cycle_tag()
    mid = _poll(p)["message_id"]
    await p.handle_callback("c1", U1, U1, mid, f"yg:c:{tag}:0:1", NOON, update_id=101)
    assert await p.handle_text(U1, U1, "Черновик <b>без</b> статуса", NOON, update_id=102) is True
    assert repo.conn.execute("SELECT COUNT(*) FROM yougile_answers").fetchone()[0] == 0
    draft = repo.conn.execute("SELECT comment FROM yougile_task_comments").fetchone()
    assert draft["comment"] == "Черновик <b>без</b> статуса"
    shown = api.calls[-1].payload
    assert shown["text"].startswith("Поручение 1 из 2")
    assert "&lt;b&gt;без&lt;/b&gt;" in shown["text"]
    assert "Не указан" in shown["text"]
    assert len(api.messages(U1, "sendMessage")) == 1

    # рестарт: фокус снят, комментарий и карточка сохранены
    p2 = type(p)(repo, api, settings, clock, source_factory=lambda: src)
    await p2.show_start(U1, NOON, update_id=103, view_kind="list")
    listed = api.calls[-1].payload
    assert "Мои поручения" in listed["text"]
    rows = repo.conn.execute(
        "SELECT status, comment FROM yougile_answers WHERE task_uuid='t1'"
    ).fetchone()
    assert rows is None  # комментарий до статуса не делает поручение отвеченным
    await p2.handle_callback(
        "c2", U1, U1, mid, f"yg:s:{tag}:0:1:d", NOON, update_id=104
    )
    ans = repo.conn.execute(
        "SELECT status, comment FROM yougile_answers WHERE task_uuid='t1'"
    ).fetchone()
    assert ans["status"] == "done"
    assert ans["comment"] == "Черновик <b>без</b> статуса"
    assert repo.conn.execute("SELECT COUNT(*) FROM yougile_task_comments").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_021_start_and_legacy_buttons_use_pilot_source_of_truth(tmp_path):
    p, repo, api, clock, src, settings = make_pilot(tmp_path)
    await p.tick(NOON)
    app = _app(p)
    # старый /start после комментария не должен показывать legacy-меню
    update = {
        "update_id": 150,
        "message": {
            "message_id": 900,
            "chat": {"type": "private", "id": U1},
            "from": {"id": U1, "is_bot": False, "first_name": "Аня"},
            "text": "/start",
        },
    }
    await app.handle_update(update)
    texts = [c.payload.get("text", "") for c in api.calls if "text" in c.payload]
    assert any("Секретарь коммуны" in t for t in texts)
    assert not any("Твоих вопросов нет" in t for t in texts)

    # прежняя кнопка «Мои вопросы» (legacy qs) ведёт в новый список
    p.repo.set_ui_state(U1, U1, 456, {"s": "main"})
    # 0.2.2: 456 — действительно актуальный legacy-экран после миграции.
    p.repo.claim_ui_owner(U1, U1, 456, "legacy:main")
    legacy = make_callback_update("qs", U1, U1, 456, update_id=151)
    await app.handle_update(legacy)
    texts = [
        t for t in (c.payload.get("text") for c in api.calls) if isinstance(t, str)
    ]
    assert any("Мои поручения" in t for t in texts)
    assert not any("Сейчас у тебя нет назначенных вопросов" in t for t in texts)

    # PENDING/неизвестный пользователь не перехватывается контуром B
    repo.conn.execute(
        "UPDATE members SET membership_state='pending' WHERE tg_user_id=?", (U1,)
    )
    repo.conn.commit()
    assert p.start_screen_enabled(U1, now=NOON) is False


def test_021_identity_coassignee_partial_and_real_conflict():
    members = [
        Member(1, ("Гоша", "Георгий"), True, True),
        Member(2, ("Илья",), True, True),
        Member(3, ("Кира",), True, True),
    ]
    # Оба подтверждены, нативный UUID неизвестен: оба получают назначение,
    # неизвестный UUID — PARTIAL_IDENTITY, не конфликт.
    r = resolve("Илья + Гоша", ("native-x",), members, {})
    assert r.confirmed == (1, 2) and r.eligible == (1, 2)
    assert r.code == "PARTIAL_IDENTITY" and r.unmapped_native == ("native-x",)
    # Часть стикера не распознана: подтверждённый соисполнитель не теряется.
    r = resolve("Илья + Незнакомец", (), members, {})
    assert r.confirmed == (2,) and r.code == "PARTIAL_IDENTITY"
    # Нативный UUID одного из подтверждённых (подмножество) — совместим.
    r = resolve("Илья + Гоша", ("yg-owner",), members, {"yg-owner": 1})
    assert r.confirmed == (1, 2) and r.code == "IDENTITY_RESOLVED"
    # Подтверждённый чужой native при полностью распознанном стикере — конфликт.
    r = resolve("Гоша", ("yg-kira",), members, {"yg-kira": 3})
    assert r.code == "CONFLICTING_ASSIGNMENT" and r.confirmed == () and r.eligible == ()


@pytest.mark.asyncio
async def test_021_reminder_only_unanswered_and_strict_deadline(tmp_path):
    p, repo, api, clock, *_ = make_pilot(
        tmp_path,
        source=FakeSource(tasks=[task("t1", "T-1", "Аня"), task("t2", "T-2", "Боря")]),
    )
    await p.tick(NOON)
    tag = p._cycle_tag()
    polls = {
        r["tg_user_id"]: dict(r)
        for r in repo.conn.execute("SELECT * FROM yougile_polls WHERE version=1")
    }
    await p.handle_callback(
        "a1", U1, U1, polls[U1]["message_id"], f"yg:s:{tag}:0:1:d", NOON, update_id=101
    )
    await p.tick(msk(2026, 12, 22, 18, 0))
    assert len(api.messages(U1, "sendMessage")) == 1  # ответившей не напоминаем
    rem = api.messages(U2, "sendMessage")
    assert len(rem) == 2  # опрос + напоминание
    assert "Продолжить опрос" in json.dumps(rem[-1].payload["reply_markup"], ensure_ascii=False)
    assert "Мои поручения" in json.dumps(rem[-1].payload["reply_markup"], ensure_ascii=False)
    # ровно в дедлайн ответ уже не принимается, экран читается
    await p.handle_callback(
        "late", U2, U2, polls[U2]["message_id"], f"yg:s:{tag}:0:1:d",
        msk(2026, 12, 22, 21, 30), update_id=102,
    )
    row = repo.conn.execute(
        "SELECT status FROM yougile_answers WHERE tg_user_id=?", (U2,)
    ).fetchone()
    assert row is None
    await p.tick(msk(2026, 12, 22, 21, 30))
    summary = json.loads(p._cycle_row()["summary_snapshot"])
    assert summary["counters"]["recipients_by_status"]["answered"] == 1
    assert summary["counters"]["recipients_by_status"]["no_response"] == 1


@pytest.mark.asyncio
async def test_021_plan_v2_reconcile_keeps_answers_and_updates_existing_screen(tmp_path):
    t1 = task("t1", "T-1", "Аня")
    t2 = task("t2", "T-2", "Аня")
    p, repo, api, clock, src, s = make_pilot(
        tmp_path, source=FakeSource(tasks=[t1, t2])
    )
    await p.tick(NOON)
    tag = p._cycle_tag()
    old = json.loads(p._cycle_row()["plan_json"])
    # Синтетическая копия реальной структуры: в v1 у Ани было только t1,
    # t2 осталась в плане без назначения (дефект старого распознавания).
    it1 = next(i for i in old["items"] if i["task_uuid"] == "t1")
    it2 = next(i for i in old["items"] if i["task_uuid"] == "t2")
    it2["assignments"] = []
    it2["assignees"] = []
    it2["merge_code"] = "UNRESOLVED"
    old["ready_recipients"] = [{"tg_user_id": U1, "items": [it1]}]
    from commune_secretary.yougile_pilot import _plan_counters

    old["counters"] = _plan_counters(
        old["items"], old.get("selection_rows") or [], old.get("excluded") or [], 1
    )
    old.pop("checksum", None)
    _save_plan(p, old)
    with repo.tx() as c:
        c.execute(
            "DELETE FROM yougile_plan_versions WHERE cycle_date=?",
            (p.cycle_date_str(),),
        )
    mid = int(
        repo.conn.execute(
            "SELECT message_id FROM yougile_polls WHERE version=1 AND tg_user_id=?", (U1,)
        ).fetchone()["message_id"]
    )
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_polls SET items_json=?, state='delivered', message_id=?,"
            " active_message_id=? WHERE cycle_date=? AND version=1 AND tg_user_id=?",
            (json.dumps([it1], ensure_ascii=False), mid, mid, p.cycle_date_str(), U1),
        )
        c.execute(
            "DELETE FROM yougile_delivery WHERE kind='survey' AND cycle_date=?",
            (p.cycle_date_str(),),
        )
        c.execute(
            "INSERT INTO yougile_delivery(action_key, cycle_date, kind, tg_user_id,"
            " state, message_id, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                p._poll_action_key("survey", U1, 1), p.cycle_date_str(), "survey", U1,
                "delivered", mid, NOON.astimezone(UTC).isoformat(),
                NOON.astimezone(UTC).isoformat(),
            ),
        )
        c.execute("DELETE FROM yougile_answers")
    # ответ и комментарий в v1
    await p.handle_callback("s1", U1, U1, mid, f"yg:s:{tag}:0:1:d", NOON, update_id=101)
    await p.handle_callback("cc", U1, U1, mid, f"yg:c:{tag}:0:1", NOON, update_id=102)
    assert await p.handle_text(U1, U1, "Сохранённый комментарий", NOON, update_id=103) is True
    before = dict(
        repo.conn.execute(
            "SELECT * FROM yougile_answers WHERE plan_version=1 AND task_uuid='t1'"
        ).fetchone()
    )
    live = {t1.uuid: t1, t2.uuid: t2}
    prep = p._reconcile_prepare(msk(2026, 12, 22, 13, 0), live_tasks=live)
    assert prep["new_version"] == 2
    result = p.activate_reconciled_plan(prep, msk(2026, 12, 22, 13, 1))
    assert result["status"] == "activated"
    again = p.activate_reconciled_plan(prep, msk(2026, 12, 22, 13, 2))
    assert again["status"] == "already_active"

    assert p._cycle_row()["plan_version"] == 2
    hist = {
        r["plan_version"]
        for r in repo.conn.execute(
            "SELECT plan_version FROM yougile_plan_versions WHERE cycle_date=?",
            (p.cycle_date_str(),),
        )
    }
    assert {1, 2} <= hist
    copied = repo.conn.execute(
        "SELECT * FROM yougile_answers WHERE plan_version=2 AND task_uuid='t1'"
    ).fetchone()
    assert copied["status"] == "done" and copied["comment"] == "Сохранённый комментарий"
    assert copied["status_update_id"] == before["status_update_id"]
    assert copied["comment_update_id"] == before["comment_update_id"]
    assert copied["answered_at"] == before["answered_at"]
    poll2 = repo.conn.execute(
        "SELECT * FROM yougile_polls WHERE version=2 AND tg_user_id=?", (U1,)
    ).fetchone()
    assert poll2["state"] == "delivered" and poll2["message_id"] == mid
    assert len(json.loads(poll2["items_json"])) == 2
    acts = {
        r["kind"]: r["state"]
        for r in repo.conn.execute(
            "SELECT kind, state FROM yougile_delivery WHERE cycle_date=?",
            (p.cycle_date_str(),),
        )
    }
    assert acts["survey_update"] == "prepared"
    sends_before = len(api.messages(U1, "sendMessage"))
    edits_before = len(api.messages(U1, "editMessageText"))
    await p.tick(msk(2026, 12, 22, 13, 3))
    assert len(api.messages(U1, "sendMessage")) == sends_before  # без повторной рассылки
    assert len(api.messages(U1, "editMessageText")) == edits_before + 1
    assert "Поручение 2 из 2" in api.messages(U1, "editMessageText")[-1].payload["text"]
    # старые кнопки v1 не меняют v2
    await p.handle_callback("old", U1, U1, mid, f"yg:s:{tag}:0:1:w", NOON, update_id=104)
    ans2 = repo.conn.execute(
        "SELECT status FROM yougile_answers WHERE plan_version=2 AND task_uuid='t1'"
    ).fetchone()
    assert ans2["status"] == "done"
    # сводка строится по одной активной версии
    snap = p._build_summary(msk(2026, 12, 22, 21, 30), json.loads(p._cycle_row()["plan_json"]))
    assert any(r["task_uuid"] == "t2" and r["status_code"] == "no_response" for r in snap["rows"])
    assert all(r["task_uuid"] != "t1" or r["status_code"] == "answered" for r in snap["rows"])


@pytest.mark.asyncio
async def test_021_reconcile_new_recipient_fallback_and_rollback(tmp_path):
    t1 = task("t1", "T-1", "Аня")
    t2 = task("t2", "T-2", "Аня")
    t3 = task("t3", "T-3", "Боря")
    p, repo, api, clock, src, s = make_pilot(
        tmp_path, source=FakeSource(tasks=[t1, t2, t3])
    )
    await p.tick(NOON)
    old = json.loads(p._cycle_row()["plan_json"])
    it1 = next(i for i in old["items"] if i["task_uuid"] == "t1")
    for it in old["items"]:
        if it["task_uuid"] in ("t2", "t3"):
            it["assignments"] = []
            it["assignees"] = []
            it["merge_code"] = "UNRESOLVED"
    old["ready_recipients"] = [{"tg_user_id": U1, "items": [it1]}]
    from commune_secretary.yougile_pilot import _plan_counters

    old["counters"] = _plan_counters(
        old["items"], old.get("selection_rows") or [], old.get("excluded") or [], 1
    )
    old.pop("checksum", None)
    _save_plan(p, old)
    with repo.tx() as c:
        c.execute(
            "DELETE FROM yougile_plan_versions WHERE cycle_date=?",
            (p.cycle_date_str(),),
        )
    mid = int(
        repo.conn.execute(
            "SELECT message_id FROM yougile_polls WHERE version=1 AND tg_user_id=?", (U1,)
        ).fetchone()["message_id"]
    )
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_polls SET items_json=?, state='delivered', message_id=?,"
            " active_message_id=? WHERE cycle_date=? AND version=1 AND tg_user_id=?",
            (json.dumps([it1], ensure_ascii=False), mid, mid, p.cycle_date_str(), U1),
        )
        c.execute(
            "DELETE FROM yougile_polls WHERE cycle_date=? AND version=1 AND tg_user_id<>?",
            (p.cycle_date_str(), U1),
        )
        c.execute("DELETE FROM yougile_answers")
        c.execute(
            "DELETE FROM yougile_delivery WHERE kind='survey' AND cycle_date=?",
            (p.cycle_date_str(),),
        )
        c.execute(
            "INSERT INTO yougile_delivery(action_key, cycle_date, kind, tg_user_id,"
            " state, message_id, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                p._poll_action_key("survey", U1, 1), p.cycle_date_str(), "survey", U1,
                "delivered", mid, NOON.astimezone(UTC).isoformat(),
                NOON.astimezone(UTC).isoformat(),
            ),
        )
    live = {t1.uuid: t1, t2.uuid: t2, t3.uuid: t3}
    prep = p._reconcile_prepare(msk(2026, 12, 22, 13, 0), live_tasks=live)
    result = p.activate_reconciled_plan(prep, msk(2026, 12, 22, 13, 1))
    assert result["status"] == "activated" and result["new_version"] == 2
    assert result["ready_recipients"] == [U1, U2]
    poll_u2 = repo.conn.execute(
        "SELECT * FROM yougile_polls WHERE version=2 AND tg_user_id=?", (U2,)
    ).fetchone()
    assert poll_u2["state"] == "prepared"
    sends_u2_before = len(api.messages(U2, "sendMessage"))
    sends_u1_before = len(api.messages(U1, "sendMessage"))
    edits_u1_before = len(api.messages(U1, "editMessageText"))
    await p.tick(msk(2026, 12, 22, 13, 2))
    assert len(api.messages(U2, "sendMessage")) == sends_u2_before + 1  # ровно один опрос
    assert len(api.messages(U1, "sendMessage")) == sends_u1_before  # без дубля
    assert len(api.messages(U1, "editMessageText")) == edits_u1_before + 1
    # fallback при окончательно недоступном старом экране: один заменяющий экран
    from tests.fake_env import TelegramError

    real_edit = api.edit_message_text

    async def bad_edit(tid, *a, **kw):
        if tid == U1:
            raise TelegramError(400, "Bad Request: message to edit not found")
        return await real_edit(tid, *a, **kw)

    # ещё одна версия v3: снова добавим задачу и проверим fallback/rollback
    prep3 = p._reconcile_prepare(msk(2026, 12, 22, 13, 3), live_tasks=live)
    api.edit_message_text = bad_edit
    try:
        res3 = p.activate_reconciled_plan(prep3, msk(2026, 12, 22, 13, 4))
        assert res3["new_version"] == 3
        before_sends = len(api.messages(U1, "sendMessage"))
        await p.tick(msk(2026, 12, 22, 13, 5))
        assert len(api.messages(U1, "sendMessage")) == before_sends + 1
        replaced = api.messages(U1, "sendMessage")[-1].payload
        assert replaced["parse_mode"] == "HTML"
        poll3 = repo.conn.execute(
            "SELECT * FROM yougile_polls WHERE version=3 AND tg_user_id=?", (U1,)
        ).fetchone()
        assert poll3["active_message_id"] != poll3["message_id"]
        # повторный тик не создаёт ещё один экран
        await p.tick(msk(2026, 12, 22, 13, 6))
        assert len(api.messages(U1, "sendMessage")) == before_sends + 1
        # кнопки старого заменённого экрана инвалидированы
        tag = p._cycle_tag()
        await p.handle_callback(
            "oldbtn",
            U1,
            U1,
            poll3["message_id"],
            f"yg:s:{tag}:0:1:d",
            msk(2026, 12, 22, 13, 6, 30),
            update_id=999,
        )
        assert (
            repo.conn.execute(
                "SELECT COUNT(*) FROM yougile_answers WHERE tg_user_id=? AND plan_version=3",
                (U1,),
            ).fetchone()[0]
            == 0
        )
    finally:
        api.edit_message_text = real_edit
    # rollback активной версии на v1: рабочая история и ответы не разрушены
    rb = p.rollback_plan_version(1, msk(2026, 12, 22, 13, 7))
    assert rb["status"] == "rolled_back"
    assert p._cycle_row()["plan_version"] == 1
    plan, err = p._read_frozen_plan(p._cycle_row())
    assert plan is not None and err is None, err
    assert plan["plan_version"] == 1


@pytest.mark.asyncio
async def test_021_transient_edit_failure_keeps_answer_without_blind_replacement(tmp_path):
    from tests.fake_env import TelegramError

    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(NOON)
    tag = p._cycle_tag()
    mid = _poll(p)["message_id"]
    real_edit = api.edit_message_text

    async def timeout_edit(tid, *a, **kw):
        raise TelegramError(0, "timed out")

    api.edit_message_text = timeout_edit
    try:
        await p.handle_callback(
            "s1", U1, U1, mid, f"yg:s:{tag}:0:1:d", NOON, update_id=101
        )
    finally:
        api.edit_message_text = real_edit
    assert repo.conn.execute("SELECT status FROM yougile_answers WHERE tg_user_id=?", (U1,)).fetchone()["status"] == "done"
    assert len(api.messages(U1, "sendMessage")) == 1  # слепого дубля экрана нет
    poll = _poll(p)
    assert poll["active_message_id"] in (None, mid)
    assert poll["refresh_pending"] == 1
    # следующий тик доставляет актуальный экран в тот же message_id
    await p.tick(msk(2026, 12, 22, 12, 1))
    assert len(api.messages(U1, "editMessageText")) >= 1
    assert len(api.messages(U1, "sendMessage")) == 1
    assert _poll(p)["refresh_pending"] == 0


@pytest.mark.asyncio
async def test_021_admin_entry_from_pilot_screen_preserves_authorization(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path, extra_settings={"admin_user_id": U1})
    await p.tick(NOON)
    await p.show_start(U1, NOON, update_id=90)
    poll = _poll(p)
    mid = poll["active_message_id"] or poll["message_id"]
    app = _app(p)
    # legacy ui_state указывает на старое сообщение, но клик пришёл с экрана пилота
    repo.set_ui_state(U1, U1, 500, {"s": "main"})
    n = len(api.calls)
    await app.handle_update(make_callback_update("am", U1, U1, mid, update_id=91))
    new = api.calls[n:]
    assert any(
        c.method == "editMessageText"
        and isinstance(c.payload.get("text"), str)
        and "Администрирование" in c.payload["text"]
        and c.payload.get("message_id") == mid
        for c in new
    )
    assert not any(
        isinstance(c.payload.get("text"), str) and "устарели" in c.payload["text"]
        for c in new
    )
    # не-админу кнопка не показывается и админка остаётся запрещённой
    p2, repo2, api2, *_ = make_pilot(tmp_path / "u2")
    await p2.tick(NOON)
    await p2.show_start(U1, NOON, update_id=92)
    kb = json.dumps(
        (api2.last(U1, "editMessageText") or api2.last(U1, "sendMessage")).payload.get(
            "reply_markup"
        ),
        ensure_ascii=False,
    )
    assert '"am"' not in kb
