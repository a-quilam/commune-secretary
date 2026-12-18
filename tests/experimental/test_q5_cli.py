"""ТЗ Q5 §B–C, §G: CLI — снимок задач, строгий реестр, simulate-summary."""

from __future__ import annotations

import json

import pytest

from commune_secretary.experimental import cli
from commune_secretary.yougile.config import COL_IN_WORK
from commune_secretary.yougile.mcp_source import MCPSource
from commune_secretary.yougile.models import StickerDefinition, Task
from commune_secretary.yougile.source import Result

SA = "067b1910-403f-481f-84a5-2bcc1438ca4d"


class FakeMCPTasks(MCPSource):
    """Фиктивный MCP-источник задач: полная доска без сети."""

    def __init__(self, tasks, *, complete=True, total=None, pages=1):
        super().__init__(lambda: "fake-token-not-a-secret", endpoint="http://mcp.invalid")
        self._tasks = tasks
        self._complete = complete
        self._total = total
        self._pages = pages

    def initialize(self) -> dict:
        return {}

    def list_open_tasks(self) -> Result:
        return Result(
            items=list(self._tasks), complete=self._complete, total=self._total, pages=self._pages
        )

    def list_stickers(self) -> Result:
        return Result(items=[StickerDefinition(uuid=SA, title="Ответственный", values=())])


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_YOUGILE_ENV_FILE", tmp_path / "absent.env")
    return tmp_path


# ==== §B: capture-tasks ====


def _capture(tmp_path, source, monkeypatch, extra=()):
    monkeypatch.setattr(cli, "_open_source", lambda args: source)
    out = tmp_path / "out"
    code = cli.main(["capture-tasks", "--mcp", "--out", str(out), *extra], env={})
    return code, out


def test_capture_tasks_full_board_and_checksum(isolated_env, monkeypatch):
    tasks = [
        Task(
            uuid="t1",
            public_id="RNDM-1",
            title="A",
            column_id=COL_IN_WORK,
            completed=False,
            archived=False,
            raw={},
            stickers={SA: "Борис"},
        ),
        Task(
            uuid="t2",
            public_id="RNDM-2",
            title="B",
            column_id="other-col",
            completed=False,
            archived=False,
            raw={},
            stickers={},
        ),
    ]
    src = FakeMCPTasks(tasks, complete=True, total=2, pages=1)
    code, out = _capture(isolated_env, src, monkeypatch)
    assert code == cli.EXIT_OK
    files = list(out.glob("surveys-tasks-*.json"))
    assert len(files) == 1
    snap = json.loads(files[0].read_text(encoding="utf-8"))
    assert snap["kind"] == "surveys_tasks_snapshot"
    # полный перечень: все колонки, включая неподходящие (Q5 §B)
    assert len(snap["tasks"]) == 2 and snap["tasks"][1]["column_id"] == "other-col"
    assert snap["page_complete"] is True and snap["total"] == 2 and snap["pages"] == 1
    assert snap["checksum"] and snap["collected_at"] and snap["data_origin"] == "real_yougile"
    assert snap["config_version"] == cli.CORE_VERSION
    # права: файл 0600, каталог 0700
    assert oct(files[0].stat().st_mode & 0o777) == "0o600"
    assert oct(out.stat().st_mode & 0o777) == "0o700"
    # переписки не читаются: description в снимке отсутствует
    assert all("description" not in t for t in snap["tasks"])


def test_capture_tasks_no_overwrite_new_version_new_file(isolated_env, monkeypatch):
    src = FakeMCPTasks(
        [Task(uuid="t1", column_id=COL_IN_WORK, completed=False, archived=False, raw={})]
    )
    code, out = _capture(isolated_env, src, monkeypatch)
    assert code == cli.EXIT_OK
    first = list(out.glob("surveys-tasks-*.json"))
    first_bytes = {p.name: p.read_bytes() for p in first}
    code2, _ = _capture(isolated_env, src, monkeypatch)
    assert code2 == cli.EXIT_OK
    names = {p.name for p in out.glob("surveys-tasks-*.json")}
    # новая версия = новый файл; существующий не перезаписан (байты те же)
    assert first_bytes == {n: (out / n).read_bytes() for n in first_bytes}
    assert len(names) >= len(first_bytes)


def test_capture_tasks_snapshot_replay_without_network(isolated_env, monkeypatch, tmp_path):
    """Replay без сети: tasks-снимок распознаётся по kind ДО _open_source,
    checksum проверяется, провенанс сохраняется из исходного снимка."""
    tasks = [
        Task(
            uuid="t1",
            public_id="RNDM-1",
            title="A",
            column_id=COL_IN_WORK,
            completed=False,
            archived=False,
            raw={},
            stickers={SA: "Борис"},
        )
    ]
    src = FakeMCPTasks(tasks, complete=True, total=1, pages=1)
    code, out = _capture(isolated_env, src, monkeypatch)
    assert code == cli.EXIT_OK
    saved = list(out.glob("surveys-tasks-*.json"))[0]
    original = json.loads(saved.read_text(encoding="utf-8"))

    out2 = tmp_path / "replay"
    # никакой подмены источника: реальный _open_source не должен вызываться
    code2 = cli.main(["capture-tasks", "--snapshot", str(saved), "--out", str(out2)], env={})
    assert code2 == cli.EXIT_OK
    replay = json.loads(list(out2.glob("surveys-tasks-*.json"))[0].read_text(encoding="utf-8"))
    assert len(replay["tasks"]) == 1 and replay["tasks"][0]["uuid"] == "t1"
    assert replay["page_complete"] is True and replay["total"] == 1
    # провенанс сохранён: collected_at и checksum исходного снимка
    assert replay["collected_at"] == original["collected_at"]
    assert replay["checksum"] == original["checksum"]
    assert replay["data_origin"] == original["data_origin"]


def test_capture_tasks_replay_detects_checksum_tamper(isolated_env, monkeypatch, tmp_path):
    src = FakeMCPTasks([])
    code, out = _capture(isolated_env, src, monkeypatch)
    assert code == cli.EXIT_OK
    saved = list(out.glob("surveys-tasks-*.json"))[0]
    tampered = json.loads(saved.read_text(encoding="utf-8"))
    tampered["tasks"].append({"uuid": "injected", "stickers": {}})
    bad = tmp_path / "tampered.json"
    bad.write_text(json.dumps(tampered), encoding="utf-8")
    code2 = cli.main(
        ["capture-tasks", "--snapshot", str(bad), "--out", str(tmp_path / "o2")], env={}
    )
    assert code2 == cli.EXIT_VALIDATION


def test_capture_tasks_rejects_path_traversal(isolated_env, monkeypatch):
    src = FakeMCPTasks([])
    monkeypatch.setattr(cli, "_open_source", lambda args: src)
    out = isolated_env / "out"
    code = cli.main(["capture-tasks", "--mcp", "--out", str(out)], env={})
    assert code == cli.EXIT_OK
    # прямая проверка валидатора: «..» не выходит за защищённый каталог
    with pytest.raises(ValueError, match="escapes"):
        cli._validate_out_path(out, "../escape.json")
    assert cli._validate_out_path(out, "sub/ok.json").exists() is False


def test_capture_tasks_no_source_no_fallback(isolated_env, monkeypatch):
    monkeypatch.setattr(cli, "_open_source", lambda args: None)
    code = cli.main(["capture-tasks", "--mcp", "--out", str(isolated_env / "o")], env={})
    assert code == cli.EXIT_VALIDATION


def test_capture_tasks_incomplete_page_marked(isolated_env, monkeypatch):
    src = FakeMCPTasks([], complete=False, total=None, pages=3)
    code, out = _capture(isolated_env, src, monkeypatch)
    assert code == cli.EXIT_OK
    snap = json.loads(list(out.glob("surveys-tasks-*.json"))[0].read_text(encoding="utf-8"))
    assert snap["page_complete"] is False and snap["total"] is None


# ==== §C: строгий реестр ====


def _roster_file(tmp_path, members):
    p = tmp_path / "roster.json"
    p.write_text(json.dumps({"members": members}), encoding="utf-8")
    return str(p)


class Args:
    roster = None
    synthetic = False
    yougile_map = None


def test_roster_no_permissive_defaults(tmp_path):
    args = Args()
    args.roster = _roster_file(
        tmp_path,
        [
            {"tg_user_id": 1, "display_name": "X"},  # нет state/can_dm
            {"tg_user_id": 2, "display_name": "Y", "membership_state": "weird", "can_dm": "yes"},
            {"display_name": "NoId"},  # без ID
        ],
    )
    members, diag = cli._load_roster(args)
    m1 = next(m for m in members if m.tg_user_id == 1)
    assert m1.membership_state is None  # НЕ active
    assert m1.can_dm is None  # НЕ True
    m2 = next(m for m in members if m.tg_user_id == 2)
    assert m2.membership_state == "weird"  # неизвестное — как есть, не active
    assert any(d["code"] == "ROSTER_ENTRY_WITHOUT_ID" for d in diag)


def test_roster_duplicate_conflict_not_resolved_by_last(tmp_path):
    args = Args()
    args.roster = _roster_file(
        tmp_path,
        [
            {"tg_user_id": 1, "display_name": "A", "membership_state": "active", "can_dm": True},
            {"tg_user_id": 1, "display_name": "B", "membership_state": "pending", "can_dm": False},
            {"tg_user_id": 1, "display_name": "A", "membership_state": "active", "can_dm": True},
        ],
    )
    members, diag = cli._load_roster(args)
    assert len(members) == 1
    conflicts = [d for d in diag if d["code"] == "ROSTER_DUPLICATE_CONFLICT"]
    assert len(conflicts) == 1
    # получатель не допускается: admission-поля нейтрализованы
    assert members[0].membership_state is None and members[0].can_dm is None


def test_youglie_map_missing_is_empty_no_auto_match(tmp_path):
    args = Args()
    args.yougile_map = None
    assert cli._load_youglie_map(args) == {}
    p = tmp_path / "map.json"
    p.write_text(json.dumps({"yg-1": 5, "yg-bad": "x"}), encoding="utf-8")
    args.yougile_map = str(p)
    assert cli._load_youglie_map(args) == {"yg-1": 5}


# ==== §G: simulate-summary ====


def test_simulate_summary_scenario_artifact(isolated_env, monkeypatch):
    tasks = [
        Task(
            uuid="t1",
            public_id="RNDM-1",
            title="A",
            column_id=COL_IN_WORK,
            completed=False,
            archived=False,
            raw={},
            stickers={SA: "Борис"},
        ),
    ]

    class R:
        def __init__(self, tid, dn):
            self.tg_user_id = tid
            self.display_name = dn
            self.membership_state = "active"
            self.all_names = []
            self.can_dm = True

    roster_path = isolated_env / "roster.json"
    roster_path.write_text(
        json.dumps(
            {
                "members": [
                    {
                        "tg_user_id": 111,
                        "display_name": "Борис",
                        "membership_state": "active",
                        "can_dm": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "_open_source", lambda args: FakeMCPTasks(tasks))
    out = isolated_env / "summ"
    code = cli.main(
        [
            "simulate-summary",
            "--mcp",
            "--roster",
            str(roster_path),
            "--scenario",
            "s01_dry_run",
            "--date",
            "2026-12-15",
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_OK
    payload = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert payload["real_telegram_calls"] == 0
    assert payload["scenario_id"] == "s01_dry_run"
    assert payload["responses_synthetic"] is True and payload["deliveries_synthetic"] is True
    assert payload["plan_checksum"]
    # dry-run: все prepared, статус not_polled (§G)
    proj = payload["actual_projection"]["111"]
    assert proj["status"] == "not_polled" and proj["prepared"] == 1
    assert payload["expected_projection"]["111"]["status"] == "not_polled"
    # план-checksum непустой и привязан к корпусу задач (Q5 §E)
    assert payload["plan_checksum"]


def test_simulate_summary_s02_expected_status(isolated_env, monkeypatch):
    tasks = [
        Task(
            uuid="t1",
            public_id="RNDM-1",
            title="A",
            column_id=COL_IN_WORK,
            completed=False,
            archived=False,
            raw={},
            stickers={SA: "Борис"},
        ),
    ]
    roster_path = isolated_env / "roster.json"
    roster_path.write_text(
        json.dumps(
            {
                "members": [
                    {
                        "tg_user_id": 111,
                        "display_name": "Борис",
                        "membership_state": "active",
                        "can_dm": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "_open_source", lambda args: FakeMCPTasks(tasks))
    out = isolated_env / "summ2"
    code = cli.main(
        [
            "simulate-summary",
            "--mcp",
            "--roster",
            str(roster_path),
            "--scenario",
            "s02_all_answered",
            "--date",
            "2026-12-15",
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_OK
    payload = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert payload["expected_projection"]["111"]["status"] == "answered"
    assert payload["actual_projection"]["111"]["status"] == "answered"


def test_plan_surveys_artifacts(isolated_env, monkeypatch):
    tasks = [
        Task(
            uuid="t1",
            public_id="RNDM-9",
            title="A",
            column_id=COL_IN_WORK,
            completed=False,
            archived=False,
            raw={},
            stickers={SA: "Борис"},
        ),
        Task(
            uuid="t2",
            public_id="RNDM-10",
            title="B",
            column_id=COL_IN_WORK,
            completed=False,
            archived=False,
            raw={},
            stickers={SA: "Незнакомец"},
        ),
    ]
    roster_path = isolated_env / "roster.json"
    roster_path.write_text(
        json.dumps(
            {
                "members": [
                    {
                        "tg_user_id": 111,
                        "display_name": "Борис",
                        "membership_state": "active",
                        "can_dm": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        cli, "_open_source", lambda args: FakeMCPTasks(tasks, complete=True, total=2)
    )
    out = isolated_env / "plan"
    code = cli.main(
        [
            "plan-surveys",
            "--mcp",
            "--roster",
            str(roster_path),
            "--date",
            "2026-12-15",
            "--out",
            str(out),
        ],
        env={},
    )
    assert code == cli.EXIT_OK
    plan_payload = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    assert plan_payload["kind"] == "surveys_plan"
    assert plan_payload["dry_run"] is True and plan_payload["actual_delivery"] is False
    assert len(plan_payload["selection_rows"]) == 2  # строка на каждую карточку
    drafts = sorted(p.name for p in (out / "drafts").glob("*.md"))
    assert drafts == ["recipient-001.md"]  # только доставляемый адресат
    text = (out / "drafts" / "recipient-001.md").read_text(encoding="utf-8")
    assert "Борис, у тебя 1 открытых поручений." in text
    assert "1. A (RNDM-9)" in text and "2. B" not in text  # чужие поручения не подмешиваются
