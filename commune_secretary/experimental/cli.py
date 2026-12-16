"""Исследовательский CLI экспериментального ядра (ТЗ §29).

Команды работают с MCP (при наличии токена), локальным снимком или
синтетическим примером. Никакой отправки Telegram; никаких изменений YouGile;
никакого LLM. Переход на файловый/тестовый источник — явный флаг.

Запуск: python -m commune_secretary.experimental.cli <command> ...
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from commune_secretary.meeting.diagnostics import build_diagnostics_json, build_diagnostics_markdown
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.rendering import (
    render_markdown,
    render_rich_json,
    render_strict_text,
)
from commune_secretary.yougile.config import YouGileConfig
from commune_secretary.yougile.mcp_source import MCP_ENDPOINT_DEFAULT, MCPSource
from commune_secretary.yougile.snapshot_source import SnapshotSource
from commune_secretary.yougile.snapshots import SnapshotStore

EXIT_OK = 0
EXIT_SOURCE_ERROR = 2
EXIT_NOT_FOUND = 3
EXIT_VALIDATION = 4

CORE_VERSION = "0.2.0-alpha1"


def _cfg(args: argparse.Namespace) -> YouGileConfig:
    return YouGileConfig()


def _meeting_date(args: argparse.Namespace) -> str:
    return args.date


def cmd_doctor(args: argparse.Namespace) -> int:
    """Проверка окружения (ТЗ §29.3): без Telegram-токена и без LLM."""
    print(f"core version: {CORE_VERSION}")
    v = sys.version_info
    print(
        f"python: {v.major}.{v.minor}.{v.micro}"
        + (" (ok, >=3.11)" if (v.major, v.minor) >= (3, 11) else " (TOO OLD)")
    )
    # происхождение пакета
    import commune_secretary

    print(f"package origin: {commune_secretary.__file__}")
    deps = ["httpx", "pydantic"]
    for d in deps:
        try:
            m = __import__(d)
            print(f"dep {d}: {getattr(m, '__version__', 'installed')}")
        except ImportError:
            print(f"dep {d}: MISSING")
    token = bool(args.env.get("YOUGILE_MCP_TOKEN"))
    print(f"YOUGILE_MCP_TOKEN: {'present' if token else 'absent (MCP reads unavailable)'}")
    print(f"mcp endpoint: {MCP_ENDPOINT_DEFAULT}")
    if args.snapshot_dir:
        store = SnapshotStore(args.snapshot_dir)
        snaps = store.list_snapshots()
        print(f"snapshots dir: {args.snapshot_dir} ({len(snaps)} files)")
    else:
        print("snapshots dir: not configured (pass --snapshot-dir)")
    print("telegram: not used by this CLI (no bot token required)")
    print("llm: not used by this CLI")
    return EXIT_OK


def cmd_inspect_source(args: argparse.Namespace) -> int:
    """Проверка доступности источника (read-only, ТЗ §9.3)."""
    src = _open_source(args)
    if src is None:
        print("SOURCE_AUTH_REQUIRED: no token; set YOUGILE_MCP_TOKEN (see OWNER_ACTIONS.md)")
        return EXIT_SOURCE_ERROR
    try:
        st = src.get_project_structure()
    except Exception as e:  # noqa: BLE001 - CLI отчёт
        print(f"source check failed: {e}")
        return EXIT_SOURCE_ERROR
    print(json.dumps(st, ensure_ascii=False)[:1000])
    return EXIT_OK


def _open_source(args: argparse.Namespace):
    """Открыть источник согласно флагам: явный переход между режимами."""
    if args.snapshot:
        return SnapshotSource.from_file(args.snapshot)
    if args.synthetic:
        from commune_secretary.experimental.fixtures import synthetic_meeting_snapshot

        return SnapshotSource(synthetic_meeting_snapshot())
    if args.mcp:
        return MCPSource.from_env(args.env, endpoint=args.mcp_endpoint)
    return None


def cmd_capture_meeting(args: argparse.Namespace) -> int:
    """Получение снимка собрания (ТЗ §29.1 шаг 2); MCP-only операция."""
    src = _open_source(args)
    if not isinstance(src, MCPSource):
        print(
            "capture-meeting requires --mcp (real source). Use --snapshot/--synthetic for replay."
        )
        return EXIT_VALIDATION
    date = _meeting_date(args)
    try:
        src.initialize()
        pages_res = src.list_meeting_pages()
        from commune_secretary.meeting.timeline import find_meeting_page

        match = find_meeting_page(list(pages_res.items), date)
        if match.page is None:
            print(f"ERROR {match.ambiguity_code or 'MEETING_PAGE_NOT_FOUND'}: {match.reason}")
            for c in match.candidates:
                print(f"  candidate: {c.page_uuid} {c.title}")
            return EXIT_NOT_FOUND
        page = src.get_meeting_page(match.page.page_uuid)
        print(f"captured page {page.page_uuid}: {page.title}")
        print(f"content chars: {len(page.content_markdown or '')}")
        return EXIT_OK
    except Exception as e:  # noqa: BLE001
        print(f"capture failed: {e}")
        return EXIT_SOURCE_ERROR


def cmd_reconstruct_meeting(args: argparse.Namespace) -> int:
    """Единая команда эксперимента (ТЗ §29.1): снимок→протокол→артефакты."""
    src = _open_source(args)
    if src is None:
        print("choose exactly one source: --mcp | --snapshot <file> | --synthetic")
        return EXIT_VALIDATION
    date = _meeting_date(args)
    try:
        if isinstance(src, MCPSource):
            src.initialize()
            pages_res = src.list_meeting_pages()
            from commune_secretary.meeting.timeline import find_meeting_page

            match = find_meeting_page(list(pages_res.items), date)
            if match.page is None:
                print(f"ERROR {match.ambiguity_code or 'MEETING_PAGE_NOT_FOUND'}: {match.reason}")
                return EXIT_NOT_FOUND
            page = src.get_meeting_page(match.page.page_uuid)
            board = src.get_board_events(_cfg(args).tasks_board_uuid)
            events = list(board.items)
            tasks: dict = {}
            histories: dict = {}
            uuids = []
            for ev in events:
                if ev.task_uuid and ev.task_uuid not in uuids:
                    uuids.append(ev.task_uuid)
            for uid in uuids:
                try:
                    tasks[uid] = src.get_task(uid)
                except Exception as e:  # noqa: BLE001
                    print(f"WARN task {uid} unavailable: {e}")
                try:
                    histories[uid] = list(src.get_task_history(uid).items)
                except Exception as e:  # noqa: BLE001
                    print(f"WARN history {uid} unavailable: {e}")
            origin = "real_yougile"
        else:
            snap = src.snapshot if isinstance(src, SnapshotSource) else None
            if snap is None:
                print("unsupported source")
                return EXIT_VALIDATION
            if snap.get("meeting", {}).get("date") and snap["meeting"]["date"] != date:
                print(
                    f"WARN: snapshot meeting date {snap['meeting']['date']} != requested {date}; "
                    "replay uses snapshot date"
                )
                date = snap["meeting"]["date"]
            page = src.get_meeting_page(_page_uuid_of(snap)) if src._page is not None else None
            events = src.get_board_events("").items
            tasks = {uid: src.get_task(uid) for uid in (snap.get("tasks") or {})}
            histories = {
                uid: src.get_task_history(uid).items for uid in (snap.get("task_histories") or {})
            }
            origin = getattr(src, "source_kind", "synthetic")

        builder = MeetingBuilder()
        out = builder.build(
            BuildInput(
                page=page,
                meeting_date=date,
                board_events=events,
                tasks=tasks,
                task_histories=histories,
                data_origin=origin,
            )
        )
        if out.model is None or out.doc is None:
            for e in out.diagnostics.entries:
                print(f"ERROR {e['code']}: {e['message']}")
            return EXIT_NOT_FOUND

        outdir = Path(args.out) if args.out else Path(f"experiments/{date}")
        outdir.mkdir(parents=True, exist_ok=True)
        _write(
            outdir / "meeting_model.json",
            json.dumps(_model_json(out), ensure_ascii=False, indent=1),
        )
        _write(outdir / "protocol.txt", render_strict_text(out.doc))
        _write(outdir / "protocol.md", render_markdown(out.doc))
        _write(
            outdir / "rich_payload.json",
            json.dumps(render_rich_json(out.doc), ensure_ascii=False, indent=1),
        )
        _write(
            outdir / "diagnostics.json",
            json.dumps(build_diagnostics_json(out), ensure_ascii=False, indent=1),
        )
        _write(outdir / "diagnostics.md", build_diagnostics_markdown(out))
        print(f"completeness: {out.model.completeness.value}")
        print(f"artifacts: {outdir}")
        return EXIT_OK
    except Exception as e:  # noqa: BLE001
        print(f"reconstruct failed: {e}")
        return EXIT_SOURCE_ERROR


def _page_uuid_of(snap: dict) -> str:
    pg = (snap.get("meeting") or {}).get("page") or {}
    return pg.get("page_uuid") or ""


def _model_json(out) -> dict:
    from dataclasses import asdict, is_dataclass
    from datetime import datetime as _dt
    from enum import Enum as _Enum

    def conv(o):
        if isinstance(o, _Enum):
            return o.value
        if isinstance(o, _dt):
            return o.isoformat()
        if is_dataclass(o) and not isinstance(o, type):
            return {k: conv(v) for k, v in asdict(o).items()}
        if isinstance(o, dict):
            return {str(k): conv(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [conv(v) for v in o]
        return o

    return conv(out.model)


def _write(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def cmd_validate_snapshot(args: argparse.Namespace) -> int:
    """Валидация снимка: checksum, schema, secrets (ТЗ §11, §29)."""
    try:
        snap = SnapshotStore(Path(args.snapshot).parent).load(args.snapshot)
    except Exception as e:  # noqa: BLE001
        print(f"SNAPSHOT_INVALID: {e}")
        return EXIT_VALIDATION
    from commune_secretary.yougile.snapshots import assert_no_secrets

    leaks = assert_no_secrets(snap)
    if leaks:
        print("SNAPSHOT_SECRET_SUSPECT:", *leaks, sep="\n  ")
        return EXIT_VALIDATION
    print(
        f"snapshot ok: schema={snap.get('schema_version')} kind={snap.get('source_kind')} sha={snap.get('content_sha256', '')[:12]}"
    )
    return EXIT_OK


def cmd_plan_surveys(args: argparse.Namespace) -> int:
    """План опросов из источника задач (ТЗ §25, §27)."""
    src = _open_source(args)
    if src is None:
        print("choose exactly one source: --mcp | --snapshot <file> | --synthetic")
        return EXIT_VALIDATION
    try:
        from commune_secretary.experimental.fixtures import synthetic_roster
        from commune_secretary.surveys.identity import IdentityResolver
        from commune_secretary.surveys.planning import SurveyPlanner

        roster = synthetic_roster() if args.synthetic else []
        from commune_secretary.clock import SystemClock

        planner = SurveyPlanner(resolver=IdentityResolver(roster))
        cycle = _meeting_date(args) or SystemClock().moscow_now().date().isoformat()
        if isinstance(src, MCPSource):
            src.initialize()
            tasks = list(src.list_open_tasks().items)
            origin = "real_yougile"
        else:
            tasks = list(src.list_open_tasks().items)
            origin = getattr(src, "source_kind", "synthetic")
        plan, sel = planner.build_plan(tasks, cycle_id=f"c-{cycle}")
        outdir = Path(args.out) if args.out else Path("surveys")
        outdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "cycle_id": plan.cycle_id,
            "data_origin": origin,
            "selected": [
                {
                    "task_uuid": i.task_uuid,
                    "public_id": i.public_id,
                    "title": i.title,
                    "column": i.column_title,
                    "assignees": [
                        {"raw": p.raw_name, "status": p.status.value, "tg_id": p.member_tg_id}
                        for p in i.assignees
                    ],
                }
                for i in plan.items
            ],
            "excluded": plan.excluded,
            "diagnostics": plan.diagnostics,
        }
        _write(outdir / "task_selection.json", json.dumps(payload, ensure_ascii=False, indent=1))
        drafts = planner.build_drafts(plan)
        ddir = outdir / "drafts"
        ddir.mkdir(exist_ok=True)
        for key, text in drafts.items():
            safe = (
                "".join(c for c in key if c.isalnum() or c in "-_ ")[:40].strip().replace(" ", "_")
                or "unknown"
            )
            _write(ddir / f"{safe}.txt", text)
        print(f"plan items: {len(plan.items)}; drafts: {len(drafts)}; artifacts: {outdir}")
        return EXIT_OK
    except Exception as e:  # noqa: BLE001
        print(f"plan-surveys failed: {e}")
        return EXIT_SOURCE_ERROR


def build_parser(env: dict) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m commune_secretary.experimental.cli")
    p.add_argument("--snapshot-dir", default="research/yougile-core/snapshots")
    p.add_argument("--mcp-endpoint", default=MCP_ENDPOINT_DEFAULT)
    p.add_argument("--env", action="store_true", help="(internal) use process env for token")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser) -> argparse.ArgumentParser:
        g = sp.add_mutually_exclusive_group()
        g.add_argument(
            "--mcp", action="store_true", help="use real MCP source (needs YOUGILE_MCP_TOKEN)"
        )
        g.add_argument("--snapshot", help="use saved snapshot file")
        g.add_argument("--synthetic", action="store_true", help="use built-in synthetic fixture")
        sp.add_argument("--date", help="meeting date YYYY-MM-DD")
        sp.add_argument("--out", help="output directory")
        return sp

    sub.add_parser("doctor", help="environment check (TZ 29.3)")
    sp = sub.add_parser("inspect-source", help="read-only source availability check")
    common(sp)
    sp = sub.add_parser("capture-meeting", help="capture meeting snapshot via MCP")
    common(sp)
    sp = sub.add_parser("reconstruct-meeting", help="full meeting experiment (TZ 29.1)")
    common(sp)
    sp = sub.add_parser("validate-snapshot", help="checksum/schema/secrets validation")
    sp.add_argument("snapshot")
    sp = sub.add_parser("plan-surveys", help="survey plan from open tasks (TZ 27)")
    common(sp)
    return p


def main(argv: list[str] | None = None, env: dict | None = None) -> int:
    import os

    e = env if env is not None else os.environ
    parser = build_parser(e)
    args = parser.parse_args(argv)
    # токен передаётся только через окружение процесса; CLI его не читает сам
    args.env = e
    handlers = {
        "doctor": cmd_doctor,
        "inspect-source": cmd_inspect_source,
        "capture-meeting": cmd_capture_meeting,
        "reconstruct-meeting": cmd_reconstruct_meeting,
        "validate-snapshot": cmd_validate_snapshot,
        "plan-surveys": cmd_plan_surveys,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
