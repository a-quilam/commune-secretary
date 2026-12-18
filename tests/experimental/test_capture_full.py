"""Y4: полный снимок собрания через MeetingCollector в capture-meeting.

Все тесты — на фиктивном MCP-источнике (сеть недоступна и не нужна):
страница шапки + события доски в окне + карточки + истории + стикеры +
предыстория + структура доски; права 0600/0700; валидация окна.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from commune_secretary.experimental import cli
from commune_secretary.yougile.errors import SourceError
from commune_secretary.yougile.mcp_source import MCPSource
from commune_secretary.yougile.models import (
    BoardEvent,
    EventType,
    MeetingPage,
    StickerDefinition,
    Task,
)
from commune_secretary.yougile.snapshots import SnapshotStore, assert_no_secrets
from commune_secretary.yougile.source import Result

MSK = timezone(timedelta(hours=3))
START = datetime(2026, 12, 15, 21, 52, tzinfo=MSK)
BOUNDARY = datetime(2026, 12, 16, 6, 0, tzinfo=MSK)
TASKS_BOARD = "1b889cc6-f953-4697-9e77-80077d24dffa"  # YouGileConfig.tasks_board_uuid


def _ev(eid: str, ts: datetime, task: str, typ: EventType) -> BoardEvent:
    return BoardEvent(
        event_id=eid,
        timestamp=ts.astimezone(UTC),
        task_uuid=task,
        task_public_id="RNDM-1",
        event_type=typ,
        source="fake",
        event_key=f"{task}:{typ.value}:{eid}",
    )


class FakeMCP(MCPSource):
    """Фиктивный MCP-источник: нормализованные данные без сети.

    get_board_events фильтрует по полученному окну [since, until] — этим
    тест проверяет, что CLI передаёт в коллектор корректные границы.
    """

    def __init__(self):
        super().__init__(lambda: "fake-token-not-a-secret", endpoint="http://mcp.invalid")
        self.page = MeetingPage(
            page_uuid="pg-1", title="Собрание 15.12.2026", content_markdown="# Собрание"
        )
        self.events = [
            _ev("ev-pre", START - timedelta(days=3), "task-1", EventType.TASK_CREATED),
            _ev("ev-1", START + timedelta(minutes=10), "task-1", EventType.TASK_CREATED),
            _ev("ev-2", BOUNDARY - timedelta(minutes=5), "task-2", EventType.TASK_MOVED),
            _ev("ev-late", BOUNDARY + timedelta(days=1), "task-2", EventType.TASK_MOVED),
        ]
        self.tasks = {
            "task-1": Task(uuid="task-1", public_id="RNDM-1", title="Вопрос 1"),
            "task-2": Task(uuid="task-2", public_id="RNDM-2", title="Вопрос 2"),
        }
        self.histories = {
            "task-1": [
                _ev("ev-1", START + timedelta(minutes=10), "task-1", EventType.TASK_CREATED)
            ],
            "task-2": [
                _ev("ev-2", BOUNDARY - timedelta(minutes=5), "task-2", EventType.TASK_MOVED)
            ],
        }
        self.calls: list[tuple[datetime | None, datetime | None]] = []
        self.structure_error: Exception | None = None
        self.prehistory_error: Exception | None = None
        self.board_events_error: Exception | None = None

    def initialize(self) -> dict:
        return {}

    def list_meeting_pages(self) -> Result:
        return Result(items=[self.page])

    def get_meeting_page(self, page_uuid: str) -> MeetingPage:
        return self.page

    def get_board_events(
        self, board_uuid: str, since: datetime | None = None, until: datetime | None = None
    ) -> Result:
        self.calls.append((since, until))
        if self.prehistory_error is not None and until == START:
            raise self.prehistory_error
        if self.board_events_error is not None and until != START:
            raise self.board_events_error
        items = [
            e
            for e in self.events
            if since is not None and until is not None and since <= e.timestamp <= until
        ]
        return Result(items=items, complete=True, raw_pages=[{"count": len(items)}])

    def get_task(self, task_uuid: str) -> Task:
        if task_uuid not in self.tasks:
            raise SourceError(f"no task {task_uuid}")
        return self.tasks[task_uuid]

    def get_task_history(self, task_uuid: str) -> Result:
        return Result(items=self.histories[task_uuid], complete=True)

    def list_stickers(self) -> Result:
        return Result(items=[StickerDefinition(uuid="st-1", title="Статус", values=("Открыт",))])

    def get_project_structure(self) -> dict:
        if self.structure_error is not None:
            raise self.structure_error
        return {"columns": [{"id": TASKS_BOARD, "title": "Задачи"}]}


@pytest.fixture
def fake(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cli, "_YOUGILE_ENV_FILE", tmp_path / "absent.env"
    )  # изоляция от боевого env
    src = FakeMCP()
    monkeypatch.setattr(cli, "_open_source", lambda args: src)
    return src


def _run(tmp_path: Path, out: Path) -> int:
    return cli.main(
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


def test_capture_full_snapshot_steps_1_3(fake, tmp_path, capsys):
    """Шаги 1–3: коллектор в снимке, extra, права 0600/0700, вывод статистики."""
    out = tmp_path / "snap"
    code = _run(tmp_path, out)
    assert code == cli.EXIT_OK
    files = list(out.glob("*.json"))
    assert len(files) == 1
    snap = SnapshotStore(out).load(files[0])

    # шаг 1: полный сбор вместо page-only
    assert len(snap["board_events"]) == 2  # ev-late вне окна не попал
    assert snap["tasks"].keys() == {"task-1", "task-2"}
    assert snap["task_histories"].keys() == snap["tasks"].keys()
    assert snap["meeting"]["page"]["page_uuid"] == "pg-1"
    assert snap["meeting"]["date"] == "2026-12-15"
    # коллектор получил окно собрания, предыстория — окно [start-7d, start]
    assert fake.calls[0] == (START, BOUNDARY)
    assert fake.calls[1] == (START - timedelta(days=7), START)
    # шаг 1.4: extra
    assert snap["extra"]["capture_window"] == {
        "since": START.isoformat(),
        "until": BOUNDARY.isoformat(),
    }
    assert snap["extra"]["publication_boundary"] == BOUNDARY.isoformat()
    assert snap["extra"]["board_structure"]
    assert len(snap["extra"]["prehistory_events"]) == 1
    assert snap["extra"]["prehistory_complete"] is True
    # шаг 3: права и отсутствие секретов
    assert (oct(files[0].stat().st_mode & 0o777)) == "0o600"
    assert (oct(out.stat().st_mode & 0o777)) == "0o700"
    assert assert_no_secrets(snap) == []
    # шаг 3: stdout — путь, sha, счётчики, флаги полноты, коды диагностики
    o = capsys.readouterr().out
    assert str(files[0]) in o
    assert snap["content_sha256"] in o
    assert "meeting events: 2" in o and "prehistory events: 1" in o
    assert "cards: 2" in o and "histories: 2" in o
    # ТЗ Q2 §4.2: у фиктивного источника нет среза открытых задач — это
    # честная диагностика неполноты, снимок не выдаётся за полный
    assert "board_events_complete" in o and "diagnostics: agenda_at_start" in o
    assert "fake-token" not in o


def test_capture_window_inversion_is_validation_error(fake, tmp_path, capsys):
    """since > until → EXIT_VALIDATION, снимок не создаётся."""
    out = tmp_path / "snap"
    code = cli.main(
        [
            "capture-meeting",
            "--mcp",
            "--date",
            "2026-12-15",
            "--meeting-start",
            BOUNDARY.isoformat(),
            "--publication-boundary",
            START.isoformat(),
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_VALIDATION
    assert "VALIDATION_ERROR" in capsys.readouterr().out
    assert not list(out.glob("*.json"))


def test_capture_naive_datetime_is_validation_error(fake, tmp_path):
    """Обязательное время с зоной: наивное ISO отклоняется без исключения."""
    code = cli.main(
        [
            "capture-meeting",
            "--mcp",
            "--date",
            "2026-12-15",
            "--meeting-start",
            "2026-12-15T21:52:00",
            "--publication-boundary",
            BOUNDARY.isoformat(),
            "--out",
            str(tmp_path / "snap"),
        ],
        env={},
    )
    assert code == cli.EXIT_VALIDATION


def test_capture_reproducible_same_window(fake, tmp_path):
    """Повторный снимок того же окна: та же дата и те же события (по ключу)."""
    out = tmp_path / "snap"
    assert _run(tmp_path, out) == cli.EXIT_OK
    assert _run(tmp_path, out) == cli.EXIT_OK
    files = sorted(out.glob("*.json"))
    assert len(files) == 2  # перезаписи нет, но содержимое сопоставимо
    snaps = [json.loads(f.read_text(encoding="utf-8")) for f in files]
    dates = {s["meeting"]["date"] for s in snaps}
    assert dates == {"2026-12-15"}
    keys = [sorted(e["event_id"] for e in s["board_events"]) for s in snaps]
    assert keys[0] == keys[1] == ["ev-1", "ev-2"]
    pre = [sorted(e["event_id"] for e in s["extra"]["prehistory_events"]) for s in snaps]
    assert pre[0] == pre[1] == ["ev-pre"]


def test_capture_source_gaps_become_diagnostics(fake, tmp_path, capsys):
    """Недоступная структура доски/предыстория — diagnostic, сбор не падает."""
    out = tmp_path / "snap"
    fake.structure_error = SourceError("structure denied")
    fake.prehistory_error = SourceError("history denied")
    code = _run(tmp_path, out)
    assert code == cli.EXIT_OK
    files = list(out.glob("*.json"))
    snap = SnapshotStore(out).load(files[0])
    assert snap["extra"]["board_structure"] is None
    assert snap["extra"]["prehistory_events"] == []
    assert snap["extra"]["prehistory_complete"] is False
    assert len(snap["board_events"]) == 2  # сбор собрания не пострадал
    o = capsys.readouterr().out
    assert "BOARD_STRUCTURE_UNAVAILABLE" in o and "PREHISTORY_UNAVAILABLE" in o
    # шаг 4: validate-snapshot печатает наличие extra-секций
    code = cli.main(["validate-snapshot", str(files[0])], env={})
    assert code == cli.EXIT_OK
    o = capsys.readouterr().out
    assert "extra.board_structure" in o and "unavailable" in o
    assert "extra.prehistory_events: 0" in o


def test_capture_collector_error_messages_are_redacted(fake, tmp_path):
    """Критерий 6: тексты диагностик коллектора в errors маскируются —
    секрет из исключения источника не попадает в снимок."""

    real_get_task = fake.get_task

    def flaky(task_uuid: str):
        if task_uuid == "task-2":
            raise SourceError("Authorization: Bearer supersecret123 failed")
        return real_get_task(task_uuid)

    fake.get_task = flaky
    out = tmp_path / "snap"
    assert _run(tmp_path, out) == cli.EXIT_OK
    snap = json.loads(list(out.glob("*.json"))[0].read_text(encoding="utf-8"))
    assert "task-2" in snap["completeness"].get("tasks_incomplete", [])
    joined = json.dumps(snap["errors"], ensure_ascii=False)
    assert "supersecret123" not in joined
    assert "[REDACTED]" in joined
    assert assert_no_secrets(snap) == []


def test_capture_completeness_messages_are_redacted(fake, tmp_path):
    """Y5-fix (дефект 1): секрет из исключения источника не попадает
    в completeness снимка; факт неполноты сохранён."""

    real_gbe = fake.get_board_events

    def failing(board_uuid, since=None, until=None):
        if until != START:  # вызов коллектора собрания (не предыстория)
            raise SourceError("board events: Authorization: Bearer supersecret123 failed")
        return real_gbe(board_uuid, since=since, until=until)

    fake.get_board_events = failing
    out = tmp_path / "snap"
    assert _run(tmp_path, out) == cli.EXIT_OK
    raw = list(out.glob("*.json"))[0].read_text(encoding="utf-8")
    assert "supersecret123" not in raw  # ни в completeness, ни в errors
    snap = json.loads(raw)
    comp = snap["completeness"]
    assert comp.get("board_events_complete") is False
    assert "supersecret123" not in json.dumps(comp, ensure_ascii=False)
    assert "supersecret123" not in json.dumps(snap["errors"], ensure_ascii=False)
    assert assert_no_secrets(snap) == []


def test_capture_validate_snapshot_prints_extra_sections(fake, tmp_path, capsys):
    """Шаг 4: validate-snapshot принимает снимок с extra и печатает наличие."""
    out = tmp_path / "snap"
    assert _run(tmp_path, out) == cli.EXIT_OK
    f = list(out.glob("*.json"))[0]
    code = cli.main(["validate-snapshot", str(f)], env={})
    assert code == cli.EXIT_OK
    o = capsys.readouterr().out
    assert "extra.board_structure: present" in o
    assert "extra.prehistory_events: 1 (complete=True)" in o
    assert "fake-token" not in o
