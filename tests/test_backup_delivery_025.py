"""Synthetic tests for the independent durable backup delivery (card 4/5)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from commune_secretary.backup_delivery import (
    BackupDelivery,
    backup_action_key,
    backup_caption,
    piece_action_key,
    pieces_for_raw,
    pieces_for_snapshot,
    protocol_message_id,
    reassemble_parts,
)
from commune_secretary.clock import FakeClock
from commune_secretary.storage import Repo
from commune_secretary.yougile_backup import BackupError, encode
from tests.fake_env import FakeApi, TelegramError

MSK = ZoneInfo("Europe/Moscow")
PROJECT = "00000000-0000-4000-8000-000000000001"
CYCLE = "2026-12-22"
CHAT = -1009000000001
THREAD = 77


def _now() -> datetime:
    return datetime(2026, 12, 23, 6, 5, tzinfo=MSK)


def _snapshot(*, task_title: str = "Задача Ивана") -> dict:
    return {
        "schema": "horsec.yougile.backup/v1",
        "schema_version": 1,
        "project_id": PROJECT,
        "cycle_date": CYCLE,
        "phase": "after",
        "capture_started": "2026-12-23T06:00:00+03:00",
        "capture_finished": "2026-12-23T06:00:02+03:00",
        "history_range": {
            "start": "2026-12-16T06:00:00+03:00",
            "end": "2026-12-23T06:00:00+03:00",
        },
        "project": {"id": PROJECT, "title": "Синтетический проект", "boards": []},
        "boards": [
            {
                "board": {"id": "00000000-0000-4000-8000-0000000000b1", "title": "Задачи"},
                "tasks": [
                    {
                        "id": "00000000-0000-4000-8000-0000000000t1",
                        "title": task_title,
                        "messages": [],
                    }
                ],
                "pages": [],
                "stickers": [],
                "events": [],
                "task_inventory": [],
                "page_inventory": [],
            }
        ],
        "errors": [],
        "complete_for_requested_scope": True,
        "limitations": ["not_atomic", "binary_attachments_not_included"],
    }


def _write_pieces(tmp_path: Path, snapshot: dict, max_bytes: int) -> tuple[list[dict], bytes]:
    raw = encode(snapshot)
    pieces = pieces_for_raw(CYCLE, raw, max_bytes=max_bytes)
    for piece in pieces:
        path = tmp_path / piece["filename"]
        path.write_bytes(piece["raw"])
        piece["path"] = str(path)
    return pieces, raw


def _delivery(tmp_repo: Repo, api: FakeApi) -> BackupDelivery:
    return BackupDelivery(tmp_repo, api, stale_seconds=120)


def _add_protocol_row(repo: Repo, *, key: str | None = None, message_id: int = 555) -> str:
    root = f"yougile:{CYCLE}:protocol:{CHAT}:{THREAD}"
    action = key or root
    with repo.tx() as c:
        c.execute(
            "INSERT INTO yougile_delivery"
            "(action_key, cycle_date, kind, state, payload_hash, message_id, created_at,"
            " updated_at, sent_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                action,
                CYCLE,
                "protocol",
                "delivered",
                "proto-hash",
                message_id,
                "2026-12-23T06:04:00+03:00",
                "2026-12-23T06:04:00+03:00",
                "2026-12-23T06:04:00+03:00",
            ),
        )
    return action


def _one_shot_api(fail_on_call: int, error: Exception) -> object:
    class FlakyApi:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def send_document(self, chat_id, document, **kwargs):
            self.calls.append(
                {"chat_id": chat_id, "document": document, **kwargs}
            )
            if len(self.calls) == fail_on_call:
                raise error
            return {"message_id": 9000 + len(self.calls)}

    return FlakyApi()


@pytest.mark.asyncio
async def test_single_backup_delivery_replies_to_protocol_and_is_idempotent(tmp_path, tmp_repo):
    api = FakeApi()
    repo = tmp_repo
    protocol_key = _add_protocol_row(repo, message_id=555)
    now = _now()
    pieces, raw = _write_pieces(tmp_path, _snapshot(), max_bytes=500_000)
    assert len(pieces) == 1
    delivery = _delivery(repo, api)

    keys = delivery.ensure_plan(
        cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=pieces, now=now
    )
    assert keys == [backup_action_key(CYCLE, CHAT, THREAD)]
    assert keys[0] != protocol_key
    assert "protocol" not in keys[0]

    summary = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now,
    )
    assert summary["state"] == "delivered"
    assert summary["delivered"] == 1
    assert len(api.calls) == 1
    call = api.calls[0]
    assert call.method == "sendDocument"
    assert call.payload["chat_id"] == CHAT
    assert call.payload["message_thread_id"] == THREAD
    assert call.payload["reply_to_message_id"] == 555
    assert call.payload["caption"] == "Резервная копия YouGile · 22.12.2026"
    assert call.payload["document"] == raw
    assert call.payload["filename"] == f"yougile-backup-{CYCLE}.json"

    row = repo.conn.execute(
        "SELECT state, payload_hash, message_id FROM yougile_delivery WHERE action_key=?",
        (keys[0],),
    ).fetchone()
    assert row["state"] == "delivered"
    assert row["payload_hash"] == hashlib.sha256(raw).hexdigest()
    assert row["message_id"] == 1001

    again = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now + timedelta(minutes=1),
    )
    assert again["state"] == "delivered"
    assert len(api.calls) == 1


@pytest.mark.asyncio
async def test_protocol_message_id_finds_first_multipart_part(tmp_path, tmp_repo):
    _add_protocol_row(tmp_repo, key=f"yougile:{CYCLE}:protocol:{CHAT}:{THREAD}:part:1:3", message_id=777)
    assert protocol_message_id(tmp_repo, CYCLE, CHAT, THREAD) == 777
    # fallback/part of another cycle never matches
    _add_protocol_row(tmp_repo, key=f"yougile:2026-12-15:protocol:{CHAT}:{THREAD}", message_id=111)
    assert protocol_message_id(tmp_repo, CYCLE, CHAT, THREAD) == 777


@pytest.mark.asyncio
async def test_rate_limit_retries_only_prepared_after_not_before(tmp_path, tmp_repo):
    api = FakeApi()
    api.fail("sendDocument", TelegramError(429, "Too Many Requests", retry_after=30))
    now = _now()
    clock = FakeClock(now)
    pieces, raw = _write_pieces(tmp_path, _snapshot(), max_bytes=500_000)
    delivery = _delivery(tmp_repo, api)
    delivery.ensure_plan(
        cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=pieces, now=clock.now()
    )
    summary = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=clock.now,
    )
    assert summary["state"] == "retry"
    key = piece_action_key(backup_action_key(CYCLE, CHAT, THREAD), pieces[0])
    row = tmp_repo.conn.execute(
        "SELECT state, attempts, not_before FROM yougile_delivery WHERE action_key=?", (key,)
    ).fetchone()
    assert row["state"] == "prepared"
    assert row["attempts"] == 1
    assert row["not_before"] == (clock.now() + timedelta(seconds=30)).isoformat()
    assert len(api.calls) == 0

    # Before not_before: no network call.
    clock.advance(seconds=10)
    early = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=clock.now,
    )
    assert early["state"] == "retry"
    assert len(api.calls) == 0

    clock.advance(seconds=21)
    done = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=clock.now,
    )
    assert done["state"] == "delivered"
    assert len(api.calls) == 1
    assert api.calls[0].payload["document"] == raw
    row = tmp_repo.conn.execute(
        "SELECT attempts FROM yougile_delivery WHERE action_key=?", (key,)
    ).fetchone()
    assert row["attempts"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [TelegramError(502, "Bad Gateway"), TelegramError(0, "timeout")]
)
async def test_ambiguous_5xx_and_timeout_become_delivery_unknown_and_never_retry(
    tmp_path, tmp_repo, error
):
    api = FakeApi()
    api.fail("sendDocument", error)
    now = _now()
    pieces, _ = _write_pieces(tmp_path, _snapshot(), max_bytes=500_000)
    delivery = _delivery(tmp_repo, api)
    delivery.ensure_plan(
        cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=pieces, now=now
    )
    summary = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now,
    )
    assert summary["state"] == "delivery_unknown"
    assert len(api.calls) == 0
    next_tick = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now + timedelta(minutes=5),
    )
    assert next_tick["state"] == "delivery_unknown"


@pytest.mark.asyncio
async def test_permanent_4xx_not_delivered_not_retried(tmp_path, tmp_repo):
    api = FakeApi()
    api.fail("sendDocument", TelegramError(400, "Bad Request: bad document"))
    now = _now()
    pieces, _ = _write_pieces(tmp_path, _snapshot(), max_bytes=500_000)
    delivery = _delivery(tmp_repo, api)
    delivery.ensure_plan(
        cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=pieces, now=now
    )
    summary = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now,
    )
    assert summary["state"] == "not_delivered"
    second = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now + timedelta(minutes=5),
    )
    assert second["state"] == "not_delivered"
    assert len(api.calls) == 0


@pytest.mark.asyncio
async def test_payload_hash_or_bytes_mismatch_never_sends(tmp_path, tmp_repo):
    api = FakeApi()
    now = _now()
    pieces, _ = _write_pieces(tmp_path, _snapshot(), max_bytes=500_000)
    delivery = _delivery(tmp_repo, api)
    delivery.ensure_plan(
        cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=pieces, now=now
    )
    # Ledger hash mismatch: plan with different bytes must be refused.
    changed = dict(pieces[0])
    changed["sha256"] = "0" * 64
    with pytest.raises(BackupError, match="backup_plan_hash_mismatch"):
        delivery.ensure_plan(
            cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=[changed], now=now
        )
    # Bytes changed after the plan: not sent, marked not_delivered.
    Path(pieces[0]["path"]).write_bytes(b"{}")
    summary = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now,
    )
    assert summary["state"] == "not_delivered"
    assert len(api.calls) == 0


@pytest.mark.asyncio
async def test_stale_sending_becomes_unknown_and_deadline_refuses(tmp_path, tmp_repo):
    api = FakeApi()
    now = _now()
    pieces, _ = _write_pieces(tmp_path, _snapshot(), max_bytes=500_000)
    delivery = _delivery(tmp_repo, api)
    delivery.ensure_plan(
        cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=pieces, now=now
    )
    key = piece_action_key(backup_action_key(CYCLE, CHAT, THREAD), pieces[0])
    with tmp_repo.tx() as c:
        c.execute(
            "UPDATE yougile_delivery SET state='sending', owner_pid=99999999,"
            " updated_at=?, attempts=1 WHERE action_key=?",
            ((now - timedelta(minutes=10)).isoformat(), key),
        )
    assert delivery.recover_stale(cycle_date=CYCLE, now=now) == 1
    row = tmp_repo.conn.execute(
        "SELECT state, last_error FROM yougile_delivery WHERE action_key=?", (key,)
    ).fetchone()
    assert row["state"] == "delivery_unknown"
    assert row["last_error"] == "sending_recovered"
    await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now,
    )
    assert len(api.calls) == 0


@pytest.mark.asyncio
async def test_multipart_parts_are_valid_json_and_only_failed_piece_retried(tmp_path, tmp_repo):
    snapshot = _snapshot()
    snapshot["boards"][0]["tasks"][0]["description"] = "Мария " * 700
    max_bytes = 2300
    raw = encode(snapshot)
    pieces = pieces_for_snapshot(snapshot, CYCLE, max_bytes=max_bytes)
    assert len(pieces) > 2
    assert [p["role"] for p in pieces][-1] == "manifest"
    for piece in pieces:
        path = tmp_path / piece["filename"]
        path.write_bytes(piece["raw"])
        piece["path"] = str(path)
        json.loads(piece["raw"].decode("utf-8"))  # every piece is valid JSON
    data_parts = [p["raw"] for p in pieces if p["role"] == "part"]
    assert reassemble_parts(data_parts) == raw
    manifest_obj = json.loads(pieces[-1]["raw"].decode("utf-8"))
    assert manifest_obj["backup_sha256"] == hashlib.sha256(raw).hexdigest()
    assert manifest_obj["parts_count"] == len(data_parts)
    assert (tmp_path / f"yougile-backup-{CYCLE}.json").exists() is False  # only served locally

    api = _one_shot_api(fail_on_call=2, error=TelegramError(429, "slow", retry_after=5))
    now = _now()
    delivery = _delivery(tmp_repo, api)
    delivery.ensure_plan(
        cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=pieces, now=now
    )
    first = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now,
    )
    assert first["state"] == "retry"
    assert first["prepared"] == 1
    assert first["delivered"] == len(pieces) - 1
    assert len(api.calls) == len(pieces)

    second = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now + timedelta(seconds=6),
    )
    assert second["state"] == "delivered"
    # Already delivered pieces were never sent again; only the failed one retried.
    sent = [c["filename"] for c in api.calls]
    assert len(sent) == len(pieces) + 1
    assert len(set(sent)) == len(pieces)
    assert sent[-1] == pieces[1]["filename"]
    assert sent.count(pieces[1]["filename"]) == 2
    assert sent.count(pieces[0]["filename"]) == 1
    raw_by_name = {p["filename"]: p["raw"] for p in pieces}
    for call in api.calls:
        assert call["document"] == raw_by_name[call["filename"]]
        assert call["caption"] == "Резервная копия YouGile · 22.12.2026"


def test_no_permanent_hash_drift_when_plan_exists(tmp_path, tmp_repo):
    api = FakeApi()
    now = _now()
    pieces, _ = _write_pieces(tmp_path, _snapshot(), max_bytes=500_000)
    delivery = _delivery(tmp_repo, api)
    delivery.ensure_plan(
        cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=pieces, now=now
    )
    # A different part count for the same cycle target is refused.
    other = pieces_for_snapshot(_snapshot(task_title="Мария " * 500), CYCLE, max_bytes=6000)
    for p in other:
        p["path"] = str(tmp_path / p["filename"])
    with pytest.raises(BackupError, match="backup_plan_changed"):
        delivery.ensure_plan(
            cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=other, now=now
        )


@pytest.mark.asyncio
async def test_429_not_before_uses_fresh_time_after_long_send(tmp_path, tmp_repo):
    clock = FakeClock(_now())

    class Slow429Api:
        async def send_document(self, *args, **kwargs):
            clock.advance(seconds=600)
            raise TelegramError(429, "Too Many Requests", retry_after=30)

    pieces, _ = _write_pieces(tmp_path, _snapshot(), max_bytes=500_000)
    delivery = BackupDelivery(tmp_repo, Slow429Api(), stale_seconds=120)
    delivery.ensure_plan(
        cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=pieces, now=clock.now()
    )
    summary = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=clock.now,
    )
    assert summary["state"] == "retry"
    key = piece_action_key(backup_action_key(CYCLE, CHAT, THREAD), pieces[0])
    row = tmp_repo.conn.execute(
        "SELECT not_before FROM yougile_delivery WHERE action_key=?", (key,)
    ).fetchone()
    assert row["not_before"] == (clock.now() + timedelta(seconds=30)).isoformat()
    assert row["not_before"] != (_now() + timedelta(seconds=30)).isoformat()


@pytest.mark.asyncio
async def test_delivery_refuses_personal_chat_without_sending(tmp_path, tmp_repo):
    api = FakeApi()
    now = _now()
    personal_chat = 123456789
    pieces, raw = _write_pieces(tmp_path, _snapshot(), max_bytes=500_000)
    delivery = _delivery(tmp_repo, api)
    delivery.ensure_plan(
        cycle_date=CYCLE,
        chat_id=personal_chat,
        thread_id=THREAD,
        pieces=pieces,
        now=now,
    )
    summary = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=personal_chat,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now,
    )
    assert summary["state"] == "not_delivered"
    assert len(api.calls) == 0
    key = piece_action_key(backup_action_key(CYCLE, personal_chat, THREAD), pieces[0])
    row = tmp_repo.conn.execute(
        "SELECT state, last_error, payload_hash FROM yougile_delivery WHERE action_key=?",
        (key,),
    ).fetchone()
    assert row["state"] == "not_delivered"
    assert row["last_error"] == "recipient_not_group_chat"
    assert row["payload_hash"] == hashlib.sha256(raw).hexdigest()


@pytest.mark.asyncio
async def test_delivery_refuses_secret_value_in_piece_bytes(tmp_path, tmp_repo):
    api = FakeApi()
    now = _now()
    snapshot = _snapshot(task_title="password=synthetic-not-real-0000")
    pieces, raw = _write_pieces(tmp_path, snapshot, max_bytes=500_000)
    delivery = _delivery(tmp_repo, api)
    delivery.ensure_plan(
        cycle_date=CYCLE, chat_id=CHAT, thread_id=THREAD, pieces=pieces, now=now
    )
    summary = await delivery.deliver(
        cycle_date=CYCLE,
        chat_id=CHAT,
        thread_id=THREAD,
        pieces=pieces,
        caption=backup_caption(CYCLE),
        now=now,
    )
    assert summary["state"] == "not_delivered"
    assert len(api.calls) == 0
    key = piece_action_key(backup_action_key(CYCLE, CHAT, THREAD), pieces[0])
    row = tmp_repo.conn.execute(
        "SELECT state, last_error, payload_hash FROM yougile_delivery WHERE action_key=?",
        (key,),
    ).fetchone()
    assert row["state"] == "not_delivered"
    assert row["last_error"] == "secret_value_in_group_copy"
    assert row["payload_hash"] == hashlib.sha256(raw).hexdigest()
