"""Регрессия приёмки Q5: tasks-снимок → план опросов без сети (ТЗ Q5 §B → §E).

Два дефекта, найденных на реальном прогоне:
* D1 — нативные назначения терялись в tasks-снимке (неверное имя поля);
* D2 — ``plan-surveys --snapshot`` отклонял tasks-снимок (meeting-загрузчик).
"""

from __future__ import annotations

import json

import pytest

from commune_secretary.experimental import cli
from commune_secretary.surveys.task_selection import STICKER_ASSIGNEE
from commune_secretary.yougile.config import COL_IN_WORK
from commune_secretary.yougile.models import Task

SA = STICKER_ASSIGNEE  # стикер «Ответственный»; реальный uuid не является персональными данными


def _task(**kw) -> Task:
    base = dict(
        uuid="u-1",
        public_id="RNDM-1",
        title="T",
        column_id=COL_IN_WORK,
        completed=False,
        archived=False,
        raw={},
    )
    base.update(kw)
    return Task(**base)


def _roster(tmp_path, members) -> str:
    p = tmp_path / "roster.json"
    p.write_text(json.dumps({"members": members}, ensure_ascii=False), encoding="utf-8")
    return str(p)


def _write(tmp_path, payload, name="snap.json") -> str:
    p = tmp_path / name
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(p)


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    """Без настоящего .env (как в test_q5_cli): источник — только аргументы CLI."""
    monkeypatch.setattr(cli, "_YOUGILE_ENV_FILE", tmp_path / "absent.env")
    return tmp_path


# ---- D1: нативные назначения сохраняются в снимке ----


def test_capture_tasks_snapshot_keeps_native_assignees(tmp_path):
    t = _task(assignee_user_ids=("yu-1",))
    entry = cli._task_json_entry(t)
    assert entry["assignee_user_ids"] == ["yu-1"]
    payload = cli._tasks_snapshot_payload(
        origin="real_yougile", tasks=[t], stickers=[], page_complete=True, total=1, pages=1
    )
    loaded = cli._read_tasks_snapshot_file(_write(tmp_path, payload))
    assert loaded is not None
    src = cli._TasksSnapshotSource(loaded)
    assert [x.assignee_user_ids for x in src.list_open_tasks().items] == [("yu-1",)]


def test_capture_tasks_snapshot_old_key_still_readable(tmp_path):
    """Снимки, записанные до исправления (assigned_user_ids), остаются читаемыми."""
    payload = {
        "kind": cli.TASKS_SNAPSHOT_KIND,
        "schema": cli.TASKS_SNAPSHOT_SCHEMA,
        "origin": "real_yougile",
        "page_complete": True,
        "total": 1,
        "pages": 1,
        "tasks": [
            {
                "uuid": "u-1",
                "public_id": "RNDM-1",
                "title": "T",
                "column_id": COL_IN_WORK,
                "completed": False,
                "archived": False,
                "assigned_user_ids": ["yu-1"],
                "stickers": {},
            }
        ],
        "stickers": [],
    }
    loaded = cli._read_tasks_snapshot_file(_write(tmp_path, payload))
    assert loaded is not None
    src = cli._TasksSnapshotSource(loaded)
    assert [x.assignee_user_ids for x in src.list_open_tasks().items] == [("yu-1",)]


# ---- D2: plan-surveys читает tasks-снимок ----


@pytest.mark.parametrize("origin,real", [("real_yougile", True), ("synthetic", False)])
def test_plan_surveys_reads_capture_tasks_snapshot(tmp_path, isolated_env, origin, real):
    t = _task(
        uuid="u-42",
        public_id="RNDM-42",
        title="Проектор в подвал",
        assignee_user_ids=(),
        stickers={SA: "УЧАСТНИК ТЕСТОВЫЙ"},
    )
    payload = cli._tasks_snapshot_payload(
        origin=origin, tasks=[t], stickers=[], page_complete=True, total=1, pages=1
    )
    snap = _write(tmp_path, payload)
    out = tmp_path / "out"
    code = cli.main(
        [
            "plan-surveys",
            "--snapshot",
            snap,
            "--roster",
            _roster(
                tmp_path,
                [
                    {
                        "tg_user_id": 1000000001,
                        "display_name": "Участник Тестовый",
                        "membership_state": "active",
                        "can_dm": True,
                    }
                ],
            ),
            "--date",
            "2026-12-15",
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_OK
    plan = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    assert plan["snapshot_checksum"] and plan["status"] == "complete"
    assert plan["recipient_index"] == {"1000000001": 1}
    assert (out / "drafts" / "recipient-001.md").exists()
    assert (out.stat().st_mode & 0o777) == 0o700
    assert (out / "plan.json").stat().st_mode & 0o777 == 0o600


def test_plan_surveys_raw_snapshot_normalized_like_live_source(tmp_path, isolated_env):
    """Исходный снимок (horsec-yg-task-snapshot/1, сырые карточки YouGile) читается тем же
    нормализатором, что и живой источник; нативные назначения и стикеры сохраняются."""
    raw_item = {
        "id": "u-141",
        "taskId": "RNDM-141",
        "title": "Взаимодействие",
        "columnId": COL_IN_WORK,
        "complete": False,
        "archived": False,
        "assignedUserIds": ["yu-1"],
        "stickers": {SA: "Участник Тестовый"},
    }
    payload = {
        "schema": cli.RAW_TASKS_SNAPSHOT_SCHEMA,
        "board_uuid": "b-1",
        "data_origin": "mcp",
        "collected_at": "2026-12-18T02:50:52+00:00",
        "count": 1,
        "total_items": 1,
        "page_complete": True,
        "pages": 1,
        "checksum": "c" * 64,
        "items": [raw_item],
    }
    snap = _write(tmp_path, payload)
    src = cli._open_tasks_source(type("A", (), {"snapshot": snap})())
    assert isinstance(src, cli._TasksSnapshotSource) and src.real_data is True
    task = src.list_open_tasks().items[0]
    assert task.uuid == "u-141" and task.public_id == "RNDM-141" and task.completed is False
    assert task.assignee_user_ids == ("yu-1",) and task.stickers == {SA: "Участник Тестовый"}
    assert src.list_open_tasks().complete is True and src.list_open_tasks().total == 1

    ymap = tmp_path / "ymap.json"
    ymap.write_text(json.dumps({"yu-1": 1000000001}), encoding="utf-8")
    out = tmp_path / "out"
    code = cli.main(
        [
            "plan-surveys",
            "--snapshot",
            snap,
            "--roster",
            _roster(
                tmp_path,
                [
                    {
                        "tg_user_id": 1000000001,
                        "display_name": "Участник Тестовый",
                        "membership_state": "active",
                        "can_dm": True,
                    }
                ],
            ),
            "--yougile-map",
            str(ymap),
            "--date",
            "2026-12-15",
            "--out",
            str(out),
        ],
        env={},
    )
    # стикер и нативный ID → один получатель: множества равны → SOURCES_MATCH → черновик
    assert code == cli.EXIT_OK
    plan = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    assert plan["recipient_index"] == {"1000000001": 1}
    assert plan["items"][0]["assignments"][0]["identity_status"] == "resolved"
    assert (out.stat().st_mode & 0o777) == 0o700


def test_plan_surveys_source_error_is_exit_code_not_traceback(tmp_path, capsys):
    """Ошибка источника — код выхода с сообщением, а не необработанное исключение."""
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps({"kind": cli.TASKS_SNAPSHOT_KIND, "tasks": [{"no_uuid": 1}]}), encoding="utf-8"
    )
    code = cli.main(
        [
            "plan-surveys",
            "--snapshot",
            str(bad),
            "--roster",
            _roster(tmp_path, []),
            "--out",
            str(tmp_path / "o"),
        ],
        env={},
    )
    assert code == cli.EXIT_SOURCE_ERROR
    assert "plan-surveys failed:" in capsys.readouterr().out


def test_simulate_summary_reads_capture_tasks_snapshot(tmp_path, isolated_env):
    t = _task(
        uuid="u-42", public_id="RNDM-42", title="Проектор", stickers={SA: "УЧАСТНИК ТЕСТОВЫЙ"}
    )
    payload = cli._tasks_snapshot_payload(
        origin="synthetic", tasks=[t], stickers=[], page_complete=True, total=1, pages=1
    )
    snap = _write(tmp_path, payload)
    out = tmp_path / "out"
    code = cli.main(
        [
            "simulate-summary",
            "--snapshot",
            snap,
            "--roster",
            _roster(
                tmp_path,
                [
                    {
                        "tg_user_id": 1000000001,
                        "display_name": "Участник Тестовый",
                        "membership_state": "active",
                        "can_dm": True,
                    }
                ],
            ),
            "--scenario",
            "s03_no_responses",
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_OK
    q = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert q["real_telegram_calls"] == 0 and q["scenario_id"] == "s03_no_responses"
    assert q["data_origin"] == cli.TASKS_SNAPSHOT_KIND  # не real_yougile: только синтетика
