"""Q6 P1 (19): строгий JSON в CLI — RFC 8259 без NaN/±Infinity и переполнения.

Дефект ревизии: ``_read_tasks_snapshot_file`` принимал ``NaN``/``Infinity``,
а writers capture-tasks / plan-surveys / simulate-summary писали голые
``NaN``/``Infinity`` (невалидный JSON). Регрессия — через публичный CLI.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from commune_secretary.experimental import cli
from commune_secretary.surveys.task_selection import STICKER_ASSIGNEE
from commune_secretary.yougile.config import COL_IN_WORK
from commune_secretary.yougile.models import Task

SA = STICKER_ASSIGNEE
GOOD_TS = "2026-12-15T00:00:00Z"
ROSTER = {
    "members": [
        {
            "tg_user_id": 1000000001,
            "display_name": "Участник А",
            "membership_state": "active",
            "can_dm": True,
        }
    ]
}


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_YOUGILE_ENV_FILE", tmp_path / "absent.env")
    return tmp_path


def _task(**kw) -> Task:
    base = dict(
        uuid="u-1",
        public_id="RNDM-1",
        title="T",
        column_id=COL_IN_WORK,
        completed=False,
        archived=False,
        raw={},
        stickers={SA: "Участник А"},
    )
    base.update(kw)
    return Task(**base)


def _strict_loads(text: str):
    def reject(value: str):
        raise ValueError(f"non-finite JSON in output: {value}")

    return json.loads(text, parse_constant=reject)


def _valid_snapshot(tmp_path, task: Task) -> Path:
    payload = cli._tasks_snapshot_payload(
        origin="synthetic", tasks=[task], stickers=[], page_complete=True, total=1, pages=1
    )
    p = tmp_path / "good.json"
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return p


def _bad_snapshot(tmp_path, value, *, name: str = "bad.json") -> Path:
    """Дефектный вход: json.dumps с allow_nan=True даёт голые NaN/Infinity."""
    snap = {
        "kind": "surveys_tasks_snapshot",
        "schema_version": 1,
        "source": {"kind": "snapshot_file"},
        "collected_at": GOOD_TS,
        "total": value,
        "tasks": [],
    }
    p = tmp_path / name
    p.write_text(json.dumps(snap, allow_nan=True), encoding="utf-8")
    return p


def _roster(tmp_path) -> str:
    p = tmp_path / "roster.json"
    p.write_text(json.dumps(ROSTER, ensure_ascii=False), encoding="utf-8")
    return str(p)


# ==== строгий парсер/сериализатор ====


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_strict_json_loads_rejects_non_finite_constant(literal):
    with pytest.raises(cli.NonFiniteJSONError, match="non-finite JSON constant"):
        cli._strict_json_loads(f'{{"total": {literal}}}')


@pytest.mark.parametrize("literal", ["1e309", "-1e309"])
def test_strict_json_loads_rejects_overflow_literal(literal):
    with pytest.raises(cli.NonFiniteJSONError, match="out of finite range"):
        cli._strict_json_loads(f'{{"total": {literal}}}')


def test_strict_json_loads_keeps_nan_strings_and_finite_numbers():
    # строки "NaN"/"Infinity" — валидные JSON-строки, не запрещаем их
    data = cli._strict_json_loads('{"title": "NaN", "note": "Infinity", "n": 1.5, "i": 1}')
    assert data == {"title": "NaN", "note": "Infinity", "n": 1.5, "i": 1}


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_json_dumps_rejects_non_finite(value):
    with pytest.raises(ValueError):
        cli._json_dumps({"total": value})


# ==== публичный CLI: capture-tasks отклоняет дефектный снимок ====


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_cli_capture_tasks_rejects_non_finite_snapshot(isolated_env, capsys, value):
    bad = _bad_snapshot(isolated_env, value)
    out = isolated_env / "out"
    code = cli.main(["capture-tasks", "--snapshot", str(bad), "--out", str(out)], env={})
    printed = capsys.readouterr().out
    assert code == cli.EXIT_VALIDATION and code != 0
    assert "VALIDATION_ERROR" in printed
    assert "non-finite JSON constant" in printed
    assert "surveys_tasks_snapshot" not in printed  # исходный снимок не печатается
    assert not out.exists()
    assert list(isolated_env.glob("out/**/*.json")) == []


def test_cli_capture_tasks_rejects_nested_non_finite(isolated_env, capsys):
    snap = {
        "kind": "surveys_tasks_snapshot",
        "schema_version": 1,
        "collected_at": GOOD_TS,
        "total": 1,
        "tasks": [
            {
                "uuid": "u-1",
                "title": "T",
                "column_id": COL_IN_WORK,
                "completed": False,
                "archived": False,
                "weight": float("-inf"),
            }
        ],
    }
    bad = isolated_env / "nested.json"
    bad.write_text(json.dumps(snap, allow_nan=True), encoding="utf-8")
    out = isolated_env / "out-nested"
    code = cli.main(["capture-tasks", "--snapshot", str(bad), "--out", str(out)], env={})
    assert code == cli.EXIT_VALIDATION
    assert "VALIDATION_ERROR" in capsys.readouterr().out
    assert not out.exists()


def test_cli_capture_tasks_rejects_overflow_literal(isolated_env, capsys):
    bad = isolated_env / "overflow.json"
    bad.write_text(
        '{"kind": "surveys_tasks_snapshot", "schema_version": 1, '
        f'"collected_at": "{GOOD_TS}", "total": 1e309, "tasks": []}}',
        encoding="utf-8",
    )
    out = isolated_env / "out-ovf"
    code = cli.main(["capture-tasks", "--snapshot", str(bad), "--out", str(out)], env={})
    assert code == cli.EXIT_VALIDATION
    assert "out of finite range" in capsys.readouterr().out
    assert not out.exists()


def test_public_cli_subprocess_rejects_non_finite(tmp_path):
    """Настоящий публичный вход: ``python -m commune_secretary.experimental.cli``."""
    bad = _bad_snapshot(tmp_path, float("nan"))
    out = tmp_path / "sub-out"
    src_root = Path(__file__).resolve().parents[2]
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "")}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "commune_secretary.experimental.cli",
            "capture-tasks",
            "--snapshot",
            str(bad),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=str(src_root),
        env=env,
    )
    assert proc.returncode == cli.EXIT_VALIDATION
    assert "VALIDATION_ERROR" in proc.stdout
    assert "non-finite JSON constant" in proc.stdout
    assert not out.exists()


@pytest.mark.parametrize("command", ["plan-surveys", "simulate-summary"])
def test_cli_plan_and_simulate_reject_non_finite_snapshot(isolated_env, capsys, command):
    bad = _bad_snapshot(isolated_env, float("nan"), name=f"bad-{command}.json")
    out = isolated_env / f"out-{command}"
    code = cli.main(
        [command, "--snapshot", str(bad), "--roster", _roster(isolated_env), "--out", str(out)],
        env={},
    )
    printed = capsys.readouterr().out
    assert code == cli.EXIT_VALIDATION
    assert "VALIDATION_ERROR" in printed and "non-finite JSON constant" in printed
    assert not out.exists()


# ==== валидный replay сохраняет контракт ====


def test_cli_capture_tasks_replays_valid_snapshot_with_nan_text(isolated_env, capsys):
    t = _task(uuid="u-1", public_id="RNDM-1", title="NaN", stickers={SA: "Infinity"})
    snap = _valid_snapshot(isolated_env, t)
    out = isolated_env / "out-good"
    code = cli.main(["capture-tasks", "--snapshot", str(snap), "--out", str(out)], env={})
    assert code == cli.EXIT_OK
    files = list(out.glob("surveys-tasks-*.json"))
    assert len(files) == 1
    assert oct(files[0].stat().st_mode & 0o777) == "0o600"
    text = files[0].read_text(encoding="utf-8")
    assert '"title": "NaN"' in text  # строка "NaN" — валидный JSON
    parsed = _strict_loads(text)
    assert parsed["kind"] == cli.TASKS_SNAPSHOT_KIND
    assert parsed["tasks"][0]["title"] == "NaN"


def test_cli_plan_surveys_valid_strict_json_and_private_drafts(isolated_env):
    t = _task(uuid="u-1", public_id="RNDM-1", title="T", stickers={SA: "Участник А"})
    snap = _valid_snapshot(isolated_env, t)
    out = isolated_env / "out-plan"
    code = cli.main(
        [
            "plan-surveys",
            "--snapshot",
            str(snap),
            "--roster",
            _roster(isolated_env),
            "--date",
            "2026-12-15",
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_OK
    plan = _strict_loads((out / "plan.json").read_text(encoding="utf-8"))
    assert plan["kind"] == "surveys_plan"
    assert (out / "drafts" / "recipient-001.md").exists()
    # P3 (17): новый drafts/ явно 0700, независимо от umask
    assert (out / "drafts").stat().st_mode & 0o777 == 0o700


def test_cli_simulate_summary_valid_strict_json(isolated_env):
    t = _task(uuid="u-1", public_id="RNDM-1", title="T", stickers={SA: "Участник А"})
    snap = _valid_snapshot(isolated_env, t)
    out = isolated_env / "out-summ"
    code = cli.main(
        [
            "simulate-summary",
            "--snapshot",
            str(snap),
            "--roster",
            _roster(isolated_env),
            "--scenario",
            "s03_no_responses",
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_OK
    q = _strict_loads((out / "summary.json").read_text(encoding="utf-8"))
    assert q["real_telegram_calls"] == 0 and q["scenario_id"] == "s03_no_responses"


# ==== граница писателей: искусственный невалидный payload ====


def test_capture_tasks_writer_refuses_non_finite_payload(isolated_env, monkeypatch, capsys):
    """Строгая сериализация на нижней границе записи capture-tasks."""
    snap = {
        "kind": "surveys_tasks_snapshot",
        "collected_at": GOOD_TS,
        "page_complete": True,
        "total": float("nan"),
        "pages": 1,
        "tasks": [],
        "stickers": [],
    }
    ignored = isolated_env / "ignored.json"
    ignored.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli, "_read_tasks_snapshot_file", lambda path: snap)
    out = isolated_env / "out-writer"
    code = cli.main(["capture-tasks", "--snapshot", str(ignored), "--out", str(out)], env={})
    assert code == cli.EXIT_VALIDATION
    assert "VALIDATION_ERROR" in capsys.readouterr().out
    assert list(out.iterdir()) == []  # ни артефакта, ни временных файлов


def test_plan_surveys_writer_refuses_non_finite_payload(isolated_env, monkeypatch, capsys):
    """Строгая сериализация плана до побочных записей: нет ни plan.json, ни drafts/."""
    t = _task(uuid="u-1", public_id="RNDM-1", title="T", stickers={SA: "Участник А"})
    snap = _valid_snapshot(isolated_env, t)
    real_payload = cli._plan_payload

    def bad_payload(plan):
        p = real_payload(plan)
        p["non_finite"] = float("inf")
        return p

    monkeypatch.setattr(cli, "_plan_payload", bad_payload)
    out = isolated_env / "out-plan-bad"
    code = cli.main(
        [
            "plan-surveys",
            "--snapshot",
            str(snap),
            "--roster",
            _roster(isolated_env),
            "--date",
            "2026-12-15",
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_VALIDATION
    assert "VALIDATION_ERROR" in capsys.readouterr().out
    assert not (out / "plan.json").exists()
    assert not (out / "drafts").exists()
    assert list(out.iterdir()) == []


def test_simulate_summary_writer_keeps_existing_file_on_error(isolated_env, monkeypatch, capsys):
    """Ошибка сериализации не заменяет существующий summary.json и не оставляет .tmp."""
    from commune_secretary.surveys import summary as summary_mod

    t = _task(uuid="u-1", public_id="RNDM-1", title="T", stickers={SA: "Участник А"})
    snap = _valid_snapshot(isolated_env, t)
    monkeypatch.setattr(
        summary_mod,
        "aggregate_recipient",
        lambda rows: {"status": "not_polled", "non_finite": float("nan")},
    )
    out = isolated_env / "out-summ-bad"
    out.mkdir()
    existing = out / "summary.json"
    existing.write_text('{"previous": true}', encoding="utf-8")
    code = cli.main(
        [
            "simulate-summary",
            "--snapshot",
            str(snap),
            "--roster",
            _roster(isolated_env),
            "--scenario",
            "s03_no_responses",
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_VALIDATION
    assert "VALIDATION_ERROR" in capsys.readouterr().out
    assert existing.read_text(encoding="utf-8") == '{"previous": true}'
    assert [p.name for p in out.iterdir()] == ["summary.json"]
