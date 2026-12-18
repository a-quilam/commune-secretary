"""ТЗ Q2 §4.7/§4.2: CLI — --require-complete, машиночитаемый отчёт полноты,
agenda_at_start в снимке capture-meeting. Только синтетика, без сети.
"""

from __future__ import annotations

import json
from pathlib import Path

from commune_secretary.experimental import cli
from commune_secretary.experimental.fixtures import synthetic_meeting_snapshot
from commune_secretary.yougile.snapshots import SnapshotStore


def test_reconstruct_synthetic_writes_report_with_required_fields(tmp_path, capsys):
    out = tmp_path / "art"
    code = cli.main(["reconstruct-meeting", "--synthetic", "--out", str(out)])
    assert code == cli.EXIT_OK
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    # все четыре обязательных поля машинного отчёта (ТЗ Q2 §4.7)
    assert report["draft_generated"] is True
    assert report["reconstruction_completeness"] == "partial"  # синтетика без среза повестки
    assert report["source_complete"] is False
    assert report["historical_version"] == "unknown"
    stdout = capsys.readouterr().out
    assert "completeness: partial" in stdout
    assert "source_complete: False" in stdout
    assert "historical_version: unknown" in stdout


def test_reconstruct_require_complete_partial_is_validation_error(tmp_path, capsys):
    out = tmp_path / "art"
    code = cli.main(["reconstruct-meeting", "--synthetic", "--out", str(out), "--require-complete"])
    assert code == cli.EXIT_VALIDATION
    assert "VALIDATION" in capsys.readouterr().out


def _full_snapshot(tmp_path: Path) -> Path:
    snap = synthetic_meeting_snapshot()
    snap["extra"] = {
        "agenda_at_start": {
            "task-200": {"public_id": "SYN-200", "title": "Новый вопрос", "column_id": "col"}
        },
        "agenda_at_start_complete": True,
    }
    snap["completeness"] = {
        "board_events_complete": True,
        "agenda_at_start_complete": True,
    }
    snap.pop("content_sha256", None)  # пересчитать после мутации
    store = SnapshotStore(tmp_path / "snaps")
    return store.save(snap)


def test_reconstruct_full_source_complete_report(tmp_path, capsys):
    path = _full_snapshot(tmp_path)
    out = tmp_path / "art"
    code = cli.main(["reconstruct-meeting", "--snapshot", str(path), "--out", str(out)])
    assert code == cli.EXIT_OK
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["source_complete"] is True
    assert report["draft_generated"] is True
    assert "reconstruction_completeness" in report
    assert "historical_version" in report


def test_capture_meeting_stores_agenda_at_start(tmp_path, monkeypatch):

    from commune_secretary.yougile.models import Task
    from tests.experimental.test_capture_full import BOUNDARY, START, FakeMCP

    fake = FakeMCP()
    fake.open_tasks = [
        Task(uuid="task-1", public_id="RNDM-1", title="Вопрос 1", column_id="col-work")
    ]

    def list_open_tasks():
        from commune_secretary.yougile.source import Result

        return Result(items=fake.open_tasks, complete=True)

    fake.list_open_tasks = list_open_tasks
    monkeypatch.setattr(cli, "_open_source", lambda args: fake)
    monkeypatch.setattr(cli, "_YOUGILE_ENV_FILE", tmp_path / "absent.env")
    out = tmp_path / "snap"
    code = cli.main(
        [
            "capture-meeting",
            "--mcp",
            "--date",
            "2026-12-15",
            "--meeting-start",
            START.isoformat(),
            "--publication-boundary",
            BOUNDARY.isoformat(),
            "--prehistory-days",
            "7",
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_OK
    files = list(out.glob("*.json"))
    snap = SnapshotStore(out).load(files[0])
    assert snap["extra"]["agenda_at_start_complete"] is True
    assert "task-1" in snap["extra"]["agenda_at_start"]
