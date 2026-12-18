"""Исследовательский CLI экспериментального ядра (ТЗ §29).

Команды работают с MCP (при наличии токена), локальным снимком или
синтетическим примером. Никакой отправки Telegram; никаких изменений YouGile;
никакого LLM. Переход на файловый/тестовый источник — явный флаг.

Запуск: python -m commune_secretary.experimental.cli <command> ...
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sys
import tempfile
from collections import Counter
from collections.abc import MutableMapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from commune_secretary.meeting.diagnostics import build_diagnostics_json, build_diagnostics_markdown
from commune_secretary.meeting.models import Completeness, Membership, QuestionOrigin
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.rendering import (
    _card_label,
    _decision_lines,
    build_rich_message,
    render_markdown,
    render_rich_json,
    render_strict_text,
)
from commune_secretary.yougile.collector import MeetingCollector, event_to_snapshot
from commune_secretary.yougile.config import SourceDiagnostics, YouGileConfig
from commune_secretary.yougile.mcp_source import MCP_ENDPOINT_DEFAULT, MCPSource
from commune_secretary.yougile.models import Task
from commune_secretary.yougile.snapshot_source import SnapshotSource
from commune_secretary.yougile.snapshots import SnapshotStore
from commune_secretary.yougile.source import Result, normalize_task

if TYPE_CHECKING:
    from commune_secretary.surveys.models import SurveyPlan
    from commune_secretary.surveys.planning import SurveyPlanner

EXIT_OK = 0
EXIT_SOURCE_ERROR = 2
EXIT_NOT_FOUND = 3
EXIT_VALIDATION = 4

CORE_VERSION = "0.2.0-alpha1"

# Паттерны утечки секретов в сообщениях исключений (C1, ревизия 16.12):
# заголовки Authorization/X-Api-Key и любые длинные Bearer-подобные
# значения, попавшие в repr ошибки (urllib/httpx могут включать заголовки).
_SECRET_PATTERNS = (
    # C1 (ревизия 16.12): значение после «authorization[:=]» может само быть
    # «Bearer TOKEN» — захват до конца строки снимает оба слоя за один проход
    re.compile(r"(?i)(authorization\s*[:=]\s*).+"),
    re.compile(r"(?i)(x-api-key\s*[:=]\s*)(\S+)"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"),
)


def _redact(text: str) -> str:
    """Маскирование секретов в произвольном тексте (ТЗ §6.3)."""
    for pat in _SECRET_PATTERNS:
        text = pat.sub(lambda m: f"{m.group(1)}[REDACTED]", text)
    return text


def _redact_deep(obj):
    """Y5-fix: редукция значений-строк в структуре (completeness снимка).

    Обход словарей/списков/строк; ключи (в т.ч. id-коды неполноты) не
    изменяются — маскируются только строковые значения.
    """
    if isinstance(obj, str):
        return _redact(obj)
    if isinstance(obj, dict):
        return {k: _redact_deep(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_redact_deep(v) for v in obj]
    return obj


def _safe_err(e: BaseException) -> str:
    """Текст исключения без секретов (ТЗ §6.3): заголовки авторизации и
    Bearer-токены маскируются; служебная диагностика не выводит токен."""
    return _redact(f"{type(e).__name__}: {e}")


# Секретный файл окружения (ТЗ §6.2–6.3): разбирается как данные (KEY=VALUE),
# без shell; переменные процесса имеют приоритет. Путь фиксируется для тестов.
_YOUGILE_ENV_FILE = Path.home() / ".config" / "horsec" / "yougile.env"


def _parse_env_file(path: Path) -> dict:
    """KEY=VALUE как данные; комментарии и пустые строки игнорируются (§6.2).

    C3 (ревизия 16.12): поддержан стандартный dotenv-синтаксис — `export
    KEY=VALUE` (префикс `export` снимается) и значения в кавычках
    (одинарных/двойных — снимаются). Некорректные имена ключей (не
    [A-Za-z_][A-Za-z0-9_]*) отбрасываются, а не попадают в env с мусорным
    именем.
    """
    out: dict = {}
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return out  # бинарный мусор вместо env-файла — тихий no-op (C2, §6.2)
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue  # мусорное имя не попадает в env (C3)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def _load_secret_env(env: dict | MutableMapping[str, str]) -> None:
    """Дополняет env токеном из защищённого файла; процессное окружение
    приоритетно; отсутствующий или нечитаемый файл — тихий no-op (§6.2–6.3).

    C2 (ревизия 16.12): «нечитаемый» — не только OSError: файл не в UTF-8
    поднимает UnicodeDecodeError, который тоже не должен ломать диагностику
    (§22).
    """
    if not _YOUGILE_ENV_FILE.is_file():
        return
    try:
        parsed = _parse_env_file(_YOUGILE_ENV_FILE)
    except (OSError, UnicodeDecodeError):
        return  # нечитаемый файл не должен ломать диагностику (§22)
    for key, value in parsed.items():
        if key not in env:
            env[key] = value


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
        print(f"source check failed: {_safe_err(e)}")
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


def _parse_iso_with_zone(value: str | None, flag: str) -> datetime:
    """Разбор обязательного ISO-момента с часовым поясом (ТЗ Y4 шаг 2).

    Наивное время или мусор — ValueError: вызывающий превращает его в
    EXIT_VALIDATION, а не в исключение.
    """
    if not value:
        raise ValueError(f"{flag} is required (ISO datetime with timezone)")
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{flag} must include a timezone offset: {value}")
    return dt


def cmd_capture_meeting(args: argparse.Namespace) -> int:
    """Полный снимок собрания через MeetingCollector (ТЗ Y4 шаг 1–3).

    MCP-only операция: страница шапки + события доски в окне собрания +
    карточки + истории + стикеры + предыстория + структура доски.
    Токен передаётся только через окружение (§6.3); снимок без секретов.
    """
    src = _open_source(args)
    if not isinstance(src, MCPSource):
        print(
            "capture-meeting requires --mcp (real source). Use --snapshot/--synthetic for replay."
        )
        return EXIT_VALIDATION
    date = _meeting_date(args)
    try:
        since = _parse_iso_with_zone(getattr(args, "meeting_start", None), "--meeting-start")
        until = _parse_iso_with_zone(
            getattr(args, "publication_boundary", None), "--publication-boundary"
        )
    except ValueError as e:
        print(f"VALIDATION_ERROR: {e}")
        return EXIT_VALIDATION
    if since > until:
        print("VALIDATION_ERROR: --meeting-start must not be after --publication-boundary")
        return EXIT_VALIDATION
    outdir_arg = getattr(args, "out", None)
    if not outdir_arg:
        print("capture-meeting requires --out DIR (snapshot directory)")
        return EXIT_VALIDATION
    prehistory_days = getattr(args, "prehistory_days", None)
    prehistory_days = 7 if prehistory_days is None else int(prehistory_days)
    outdir = Path(outdir_arg)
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
        # Y4 шаг 1: коллектор собирает страницу, события окна, карточки,
        # истории и стикеры; ошибка одного объекта не роняет сбор.
        collector = MeetingCollector(src, config=src.config)
        collected = collector.collect(
            meeting_page_uuid=match.page.page_uuid, since=since, until=until
        )
        payload = collector.to_snapshot_payload(collected)

        # Y4 шаг 1.4: extra — предыстория, структура доски, границы окна.
        diag = SourceDiagnostics()
        extra: dict = {
            "capture_window": {"since": since.isoformat(), "until": until.isoformat()},
            "publication_boundary": until.isoformat(),
            # ТЗ Q2 §4.2: снимок повестки/активных колонок на момент сбора
            "agenda_at_start": payload.get("agenda_at_start") or {},
            "agenda_at_start_complete": bool(
                collected.completeness.get("agenda_at_start_complete")
            ),
        }
        try:
            extra["board_structure"] = src.get_project_structure()
        except Exception as e:  # noqa: BLE001 - структура недоступна: diagnostic, не падать
            extra["board_structure"] = None
            diag.add(
                "BOARD_STRUCTURE_UNAVAILABLE",
                _redact(str(e)),
                entity="board_structure",
                severity="warning",
            )
        try:
            pres = src.get_board_events(
                src.config.tasks_board_uuid,
                since=since - timedelta(days=prehistory_days),
                until=since,
            )
            extra["prehistory_events"] = [event_to_snapshot(e) for e in pres.items]
            extra["prehistory_complete"] = bool(pres.complete)
            if not pres.complete:
                diag.add(
                    "PREHISTORY_INCOMPLETE",
                    "prehistory pagination incomplete",
                    entity="prehistory_events",
                    severity="warning",
                )
        except Exception as e:  # noqa: BLE001 - предыстория недоступна: diagnostic, не падать
            extra["prehistory_events"] = []
            extra["prehistory_complete"] = False
            diag.add(
                "PREHISTORY_UNAVAILABLE",
                _redact(str(e)),
                entity="prehistory_events",
                severity="warning",
            )

        # ТЗ §8.1/§23: capture-meeting сохраняет защищённый локальный снимок.
        # Сообщения диагностик (в т.ч. из коллектора) маскируются: текст
        # исключения источника не должен содержать секретов (§6.3).
        errors_payload = [
            {
                k: (_redact(v) if k == "message" and isinstance(v, str) else v)
                for k, v in e.items()
                if v is not None
            }
            for e in payload["errors"]
        ]
        store = SnapshotStore(outdir)
        snapshot = store.build_snapshot(
            source_kind="real_yougile",
            meeting_date=date,
            config_payload={"endpoint": MCP_ENDPOINT_DEFAULT},
            meeting_page=payload["meeting_page"],
            board_events=payload["board_events"],
            tasks=payload["tasks"],
            task_histories=payload["task_histories"],
            sticker_definitions=payload["sticker_definitions"],
            completeness=_redact_deep(payload["completeness"]),
            errors=errors_payload
            + [{k: v for k, v in e.items() if v is not None} for e in diag.entries],
            extra=extra,
        )
        path = store.save(snapshot, meeting_date=date)
        os.chmod(path, 0o600)  # Y4 шаг 3: файл 0600, каталог 0700
        os.chmod(outdir, 0o700)
        codes = sorted(
            {e.get("code") or "" for e in payload["errors"]} | {e["code"] for e in diag.entries}
        )
        print(f"snapshot saved: {path}")
        print(f"content_sha256: {snapshot['content_sha256']}")
        print(f"meeting events: {len(payload['board_events'])}")
        print(f"prehistory events: {len(extra['prehistory_events'])}")
        print(f"cards: {len(payload['tasks'])}")
        print(f"histories: {len(payload['task_histories'])}")
        print(
            f"completeness: {json.dumps(payload['completeness'], ensure_ascii=False, sort_keys=True)}"
        )
        print(f"diagnostics: {','.join(c for c in codes if c) or 'none'}")
        return EXIT_OK
    except Exception as e:  # noqa: BLE001
        print(f"capture failed: {_safe_err(e)}")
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
                    print(f"WARN task {uid} unavailable: {_safe_err(e)}")
                try:
                    histories[uid] = list(src.get_task_history(uid).items)
                except Exception as e:  # noqa: BLE001
                    print(f"WARN history {uid} unavailable: {_safe_err(e)}")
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
        if isinstance(src, MCPSource):
            # живой источник: срез повестки на момент сбора не получен,
            # полнота ограничена одним запросом событий (ТЗ Q2 §4.7)
            agenda: dict = {}
            agenda_complete: bool | None = False
            # полнота одного запроса событий не есть полнота протокола (Q2 §4.7),
            # но это единственный полученный источник в живом режиме
            source_complete = bool(board.complete)
            captured_at = None
        else:
            snap = src.snapshot
            compl = snap.get("completeness") or {}
            extra_snap = snap.get("extra") or {}
            agenda = extra_snap.get("agenda_at_start") or {}
            agenda_complete = compl.get("agenda_at_start_complete")
            source_complete = (
                compl.get("board_events_complete", True) is True
                and not compl.get("tasks_incomplete")
                and not compl.get("task_histories_incomplete")
                and page is not None
                and agenda_complete is True
            )
            created_raw = snap.get("created_at_utc")
            try:
                captured_at = datetime.fromisoformat(created_raw) if created_raw else None
            except ValueError:
                captured_at = None
        out = builder.build(
            BuildInput(
                page=page,
                meeting_date=date,
                board_events=events,
                tasks=tasks,
                task_histories=histories,
                data_origin=origin,
                agenda_at_start=agenda,
                agenda_at_start_complete=agenda_complete,
                captured_at=captured_at,
                source_complete=source_complete,
                page_updated_at=page.updated_at if page is not None else None,
            )
        )
        if out.model is None or out.doc is None:
            for e in out.diagnostics.entries:
                print(f"ERROR {e['code']}: {e['message']}")
            return EXIT_NOT_FOUND

        outdir = Path(args.out) if args.out else Path(f"experiments/{date}")
        real_data = isinstance(src, MCPSource)
        err = _secure_outdir(outdir, real_data=real_data)
        if err is not None:
            return err
        _write(
            outdir / "meeting_model.json",
            json.dumps(_model_json(out), ensure_ascii=False, indent=1, allow_nan=False),
        )
        _write(outdir / "protocol.txt", render_strict_text(out.doc))
        _write(outdir / "protocol.md", render_markdown(out.doc))
        _write(
            outdir / "rich_payload.json",
            json.dumps(render_rich_json(out.doc), ensure_ascii=False, indent=1, allow_nan=False),
        )
        _write(
            outdir / "diagnostics.json",
            json.dumps(build_diagnostics_json(out), ensure_ascii=False, indent=1, allow_nan=False),
        )
        _write(outdir / "diagnostics.md", build_diagnostics_markdown(out))
        # машиночитаемый отчёт полноты (ТЗ Q2 §4.7)
        comp = out.model.completeness
        _write(
            outdir / "report.json",
            json.dumps(
                {
                    "draft_generated": True,
                    "reconstruction_completeness": comp.value,
                    "source_complete": bool(out.model.source_complete),
                    "historical_version": out.model.historical_version,
                },
                ensure_ascii=False,
                indent=1,
                allow_nan=False,
            ),
        )
        # артефакты качества и сопоставления представлений (ТЗ Q3 §D)
        quality = _quality_report(out, _cfg(args))
        comparison = _comparison_report(out)
        _write(
            outdir / "quality.json",
            json.dumps(quality, ensure_ascii=False, indent=1, allow_nan=False),
        )
        _write(outdir / "candidates.tsv", _candidates_tsv(out))
        _write(outdir / "comparison.md", _comparison_markdown(comparison))
        print(f"completeness: {comp.value}")
        print(f"source_complete: {bool(out.model.source_complete)}")
        print(f"historical_version: {out.model.historical_version}")
        print(f"artifacts: {outdir}")
        lc = quality["link_coverage"]
        print(
            "link_coverage:"
            f" checked={lc['checked']} linked={lc['linked']} unavailable={lc['unavailable']}"
        )
        print(f"rich_status: {quality['rich_status']}")
        print(f"representations: {'identical' if comparison['identical'] else 'differences'}")
        if comp is Completeness.FAILED:
            print("ERROR RECONSTRUCTION_FAILED: draft is written but completeness failed")
            return EXIT_SOURCE_ERROR
        if getattr(args, "require_complete", False) and comp is not Completeness.COMPLETE:
            print(f"ERROR VALIDATION: reconstruction is {comp.value}, --require-complete requested")
            return EXIT_VALIDATION
        return EXIT_OK
    except Exception as e:  # noqa: BLE001
        print(f"reconstruct failed: {_safe_err(e)}")
        return EXIT_SOURCE_ERROR


def _page_uuid_of(snap: dict) -> str:
    pg = (snap.get("meeting") or {}).get("page") or {}
    return pg.get("page_uuid") or ""


def _model_json(out) -> dict:
    from dataclasses import asdict, is_dataclass
    from datetime import datetime as _dt
    from enum import Enum as _Enum
    from math import isfinite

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
        if isinstance(o, float) and not isfinite(o):
            # order_key agenda_only (protocol._order_key): время не установлено.
            # Infinity — не JSON (RFC 8259); в модели это отсутствие значения.
            return None
        return o

    return conv(out.model)


class NonFiniteJSONError(ValueError):
    """JSON не по RFC 8259: NaN/±Infinity или литерал, переполнивший float (P1 Q6)."""


def _reject_json_constant(value: str):
    raise NonFiniteJSONError(f"non-finite JSON constant is not allowed: {value}")


def _parse_finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise NonFiniteJSONError("JSON number out of finite range")
    return result


def _strict_json_loads(text: str):
    """Строгий разбор JSON: отклоняет NaN/±Infinity и переполнение (RFC 8259)."""
    return json.loads(text, parse_constant=_reject_json_constant, parse_float=_parse_finite_float)


def _json_dumps(payload) -> str:
    """Строгая сериализация артефактов: нечисловые float — ошибка до записи (P1 Q6)."""
    return json.dumps(payload, ensure_ascii=False, indent=1, allow_nan=False)


def _write(path: Path, content: str) -> None:
    """Атомарная запись с 0600 С МОМЕНТА СОЗДАНИЯ (ТЗ Q3 §D).

    tempfile.mkstemp создаёт файл с 0600; os.replace атомарен, поэтому
    ни на одном шаге файл не существует с более широкими правами.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _secure_outdir(outdir: Path, *, real_data: bool) -> int | None:
    """Закрытый каталог артефактов 0700 (ТЗ Q3 §D).

    Для реальных данных широкий каталог — ошибка валидации, а не тихий chmod:
    владелец должен осознанно указывать защищённый путь.
    """
    if outdir.exists() and not outdir.is_dir():
        print(f"VALIDATION_ERROR: output path is not a directory: {outdir}")
        return EXIT_VALIDATION
    if real_data and outdir.exists():
        mode = outdir.stat().st_mode & 0o777
        if mode & 0o077:
            print(
                "VALIDATION_ERROR: output directory for real data must be private (0700);"
                f" current mode {oct(mode)}"
            )
            return EXIT_VALIDATION
    outdir.mkdir(parents=True, exist_ok=True)
    os.chmod(outdir, 0o700)
    return None


def _tsv_field(value) -> str:
    """Поле TSV: табуляция и переводы строк не могут ломать колонки."""
    return str(value if value is not None else "").replace("\t", " ").replace("\n", " ")


def _candidates_tsv(out) -> str:
    """Кандидаты с осями классификации, включая исключённые (ТЗ Q3 §D)."""
    header = (
        "task_uuid\tpublic_id\ttitle\tmembership\torigin\tdisposition\tsection"
        "\treason_code\treasons"
    )
    rows = [header]
    for cc in out.classified:
        rows.append(
            "\t".join(
                _tsv_field(x)
                for x in (
                    cc.card.task_uuid,
                    cc.card.public_id,
                    cc.card.title,
                    cc.membership.value,
                    cc.origin.value,
                    cc.disposition.value,
                    cc.section.value if cc.section else "excluded",
                    cc.reason_code,
                    "; ".join(cc.membership_reasons + cc.classification_reasons),
                )
            )
        )
    return "\n".join(rows) + "\n"


def _link_coverage(out, config) -> dict:
    """Покрытие ссылками: checked / linked / unavailable + причины (ТЗ Q3 §A)."""
    has_base = bool(config.team_base)
    checked = linked = 0
    reasons: Counter = Counter()
    for q in out.model.questions:
        checked += 1
        if q.card.url:
            linked += 1
        elif not has_base:
            reasons["team_base_unverified"] += 1
        elif not q.card.public_id:
            reasons["no_public_id"] += 1
        else:
            reasons["public_id_invalid_for_url"] += 1
    return {
        "checked": checked,
        "linked": linked,
        "unavailable": checked - linked,
        "reasons": dict(sorted(reasons.items())),
    }


def _quality_report(out, config) -> dict:
    """Машиночитаемый отчёт качества реконструкции (ТЗ Q3 §D)."""
    m = out.model
    rb = build_rich_message(out.doc)
    rich_status = "limit_exceeded" if rb.exceeds_limits else "ok"
    diags = out.diagnostics
    boundaries_verified = bool(
        m.boundaries.start is not None
        and m.boundaries.end is not None
        and "BOUNDARY_CONFLICT" not in diags.codes()
    )
    return {
        "draft_generated": True,
        "source_complete": bool(m.source_complete),
        "reconstruction_completeness": m.completeness.value,
        "historical_header_version": m.historical_version,
        "boundaries_verified": boundaries_verified,
        "candidates": {
            "membership": dict(sorted(Counter(c.membership.value for c in out.classified).items())),
            "origin": dict(sorted(Counter(c.origin.value for c in out.classified).items())),
            "disposition": dict(
                sorted(Counter(c.disposition.value for c in out.classified).items())
            ),
        },
        "decisions_by_class": dict(
            sorted(Counter(q.decision_kind.value for q in m.questions).items())
        ),
        "link_coverage": _link_coverage(out, config),
        "rich_status": rich_status,
        "rich_blocks": rb.blocks_count,
        "rich_chars": rb.chars,
        "rich_api_contract": "verified per official Bot API rich-messages docs (2026-12)",
    }


def _flat_rich_text(payload: dict) -> str:
    """Плоский текст Rich-блоков «как читатель» (переиспользование rich_adapter)."""
    from commune_secretary.tg.rich_adapter import flat_text_of

    return flat_text_of((payload.get("rich_message") or {}).get("blocks") or [])


def _comparison_report(out) -> dict:
    """Равенство содержательных элементов трёх представлений (ТЗ Q3 §D).

    Сравниваются не строки/длины, а элементы: заголовки вопросов, публичные
    ID, ссылки и строки решений в protocol.txt, protocol.md и плоском тексте
    rich_payload.json.
    """
    txt = render_strict_text(out.doc)
    md = render_markdown(out.doc)
    rich_payload = render_rich_json(out.doc)
    rich_flat = _flat_rich_text(rich_payload)
    rich_raw = json.dumps(rich_payload, ensure_ascii=False)
    views = (("protocol.txt", txt), ("protocol.md", md), ("rich_payload.json", rich_flat))
    link_views = (("protocol.txt", txt), ("protocol.md", md), ("rich_payload.json", rich_raw))
    issues: list[str] = []
    for q in out.model.questions:
        title = _card_label(q.card)
        for name, s in views:
            if title not in s:
                issues.append(f"question title missing in {name}: {title}")
        pid = q.card.public_id
        if pid:
            for name, s in views:
                if pid not in s:
                    issues.append(f"public id missing in {name}: {pid}")
        if q.card.url:
            for name, s in link_views:
                if q.card.url not in s:
                    issues.append(f"link missing in {name}: {q.card.url}")
        # строки решений рендерятся только для полноценных карточек; карточки
        # в компактных блоках (не подтверждённые происхождение/принадлежность,
        # ТЗ Q3 §B) выводятся одной строкой — печатать их «Решение» было бы
        # утверждением о недоказанном, поэтому оракул их здесь не ждёт
        compact = q.origin is QuestionOrigin.UNKNOWN or q.membership is Membership.UNCERTAIN
        if not compact:
            for line in _decision_lines(q):
                for name, s in views:
                    if line not in s:
                        issues.append(f"decision line missing in {name}: {line}")
    return {"questions": len(out.model.questions), "identical": not issues, "issues": issues}


def _comparison_markdown(rep: dict) -> str:
    lines = [
        "# Сравнение представлений протокола",
        "",
        "Представления: protocol.txt (строгий текст), protocol.md (Markdown),"
        " rich_payload.json (Rich-блоки, плоский текст).",
        "",
        f"- Вопросов в модели: {rep['questions']}",
        f"- Результат: {'все содержательные элементы совпадают' if rep['identical'] else 'ЕСТЬ РАСХОЖДЕНИЯ'}",
        "",
        "## Проверенные элементы",
        "",
        "- заголовки вопросов",
        "- публичные ID карточек",
        "- ссылки на карточки (или отсутствие — без фиктивных URL)",
        "- строки решений и итогов",
        "",
        "## Расхождения",
        "",
    ]
    if rep["issues"]:
        lines += [f"- {i}" for i in rep["issues"]]
    else:
        lines.append("- нет")
    return "\n".join(lines) + "\n"


def cmd_validate_snapshot(args: argparse.Namespace) -> int:
    """Валидация снимка: checksum, schema, secrets (ТЗ §11, §29)."""
    try:
        snap = SnapshotStore(Path(args.snapshot).parent).load(args.snapshot)
    except Exception as e:  # noqa: BLE001
        print(f"SNAPSHOT_INVALID: {_safe_err(e)}")
        return EXIT_VALIDATION
    from commune_secretary.yougile.snapshots import assert_no_secrets

    leaks = assert_no_secrets(snap)
    if leaks:
        print("SNAPSHOT_SECRET_SUSPECT:", *leaks, sep="\n  ")
        return EXIT_VALIDATION
    print(
        f"snapshot ok: schema={snap.get('schema_version')} kind={snap.get('source_kind')} sha={snap.get('content_sha256', '')[:12]}"
    )
    extra = snap.get("extra") or {}
    if "board_structure" in extra:
        st = extra.get("board_structure")
        print(f"extra.board_structure: {'present' if st else 'unavailable (diagnostic)'}")
    if "prehistory_events" in extra:
        print(
            f"extra.prehistory_events: {len(extra.get('prehistory_events') or [])}"
            f" (complete={bool(extra.get('prehistory_complete'))})"
        )
    return EXIT_OK


def cmd_check_auth(args: argparse.Namespace) -> int:
    """Проверка авторизации YouGile (ТЗ §23): без вывода секретов.

    Проверяется только наличие и пригодность токена: initialize → tools/list.
    Токен не выводится, в аргументы не передаётся (ТЗ §6.3).
    """
    token = (args.env.get("YOUGILE_MCP_TOKEN") or "").strip()
    if not token:
        print("AUTH_MISSING: YOUGILE_MCP_TOKEN is not set (see OWNER_ACTIONS.md)")
        return EXIT_VALIDATION
    src = MCPSource.from_env(args.env, endpoint=args.mcp_endpoint)
    try:
        src.initialize()
    except Exception as e:  # noqa: BLE001
        print(f"AUTH_FAILED: {_safe_err(e)}")
        return EXIT_SOURCE_ERROR
    if not src.state.initialized:
        print("AUTH_FAILED: initialize did not complete")
        return EXIT_SOURCE_ERROR
    print(f"AUTH_OK: initialized; tools discovered: {len(src.state.tools)}")
    return EXIT_OK


def cmd_list_tools(args: argparse.Namespace) -> int:
    """Список фактических имён и схем MCP-инструментов (ТЗ §6.4 шаг 5)."""
    src = MCPSource.from_env(args.env, endpoint=args.mcp_endpoint)
    try:
        src.initialize()
    except Exception as e:  # noqa: BLE001
        print(f"SOURCE_UNAVAILABLE: {_safe_err(e)}")
        return EXIT_SOURCE_ERROR
    for name in sorted(src.state.tools):
        schema = src.state.tools[name]
        desc = str(schema.get("description") or "").splitlines()[0][:100]
        print(f"{name}: {desc}")
    if not src.state.tools:
        print("no tools discovered")
        return EXIT_SOURCE_ERROR
    return EXIT_OK


TASKS_SNAPSHOT_SCHEMA = "surveys-tasks/1"


def _task_json_entry(t) -> dict:
    """Машинное представление карточки для снимка/плана (без description)."""
    return {
        "uuid": t.uuid,
        "public_id": t.public_id,
        "title": t.title,
        "column_id": t.column_id,
        "completed": t.completed,
        "archived": getattr(t, "archived", None),
        "stickers": dict(t.stickers),
        # стандартное поле assignedUserIds (ТЗ Q5 §B); в Task оно хранится как
        # assignee_user_ids — писать по реальному имени атрибута, иначе
        # нативные назначения молча терялись бы в снимке
        "assignee_user_ids": list(getattr(t, "assignee_user_ids", ()) or ()),
        "url": getattr(t, "url", None),
    }


def _tasks_corpus_checksum(origin: str, tasks: list, stickers: list) -> str:
    """Checksum корпуса задач (ТЗ Q5 §B): тот же подсчёт, что и в снимке."""
    from commune_secretary.yougile.snapshots import content_sha256

    body = {
        "data_origin": origin,
        "tasks": [_task_json_entry(t) for t in tasks],
        "stickers": [
            {"uuid": s.uuid, "title": s.title, "value_type": getattr(s, "value_type", None)}
            for s in stickers
        ],
    }
    return content_sha256(body)


def _tasks_snapshot_payload(
    *, origin: str, tasks: list, stickers: list, page_complete: bool, total: int | None, pages: int
) -> dict:
    """Полный снимок открытых карточек доски (ТЗ Q5 §B).

    Переписки не читаются; description не сохраняется (кандидаты отбираются
    позже, на фазе плана); стикеры — uuid -> сырой текст.
    """
    from commune_secretary.clock import SystemClock
    from commune_secretary.yougile.snapshots import content_sha256

    body = {
        "data_origin": origin,
        "tasks": [_task_json_entry(t) for t in tasks],
        "stickers": [
            {"uuid": s.uuid, "title": s.title, "value_type": getattr(s, "value_type", None)}
            for s in stickers
        ],
    }

    return {
        "kind": "surveys_tasks_snapshot",
        "schema_version": TASKS_SNAPSHOT_SCHEMA,
        "config_version": CORE_VERSION,
        "collected_at": SystemClock().now().astimezone(UTC).isoformat(),
        "page_complete": bool(page_complete),
        "total": total,
        "pages": pages,
        "checksum": content_sha256(body),
        **body,
    }


def _validate_out_path(outdir: Path, name: str) -> Path:
    """Путь внутри защищённого каталога (ТЗ Q5 §B): обход через «..» запрещён."""
    full = (outdir / name).resolve()
    base = outdir.resolve()
    if base != full and base not in full.parents:
        raise ValueError(f"output path escapes protected directory: {name}")
    return full


TASKS_SNAPSHOT_KIND = "surveys_tasks_snapshot"
# формат «настоящего» снимка (исходный снимок, ТЗ Q5 §10.3): сырые карточки YouGile
RAW_TASKS_SNAPSHOT_SCHEMA = "horsec-yg-task-snapshot/1"


def _read_tasks_snapshot_file(path: str) -> dict | None:
    """Читает файл и распознаёт tasks-снимок (ТЗ Q5 §B → §E).

    Поддержаны оба формата:
    * ``kind == "surveys_tasks_snapshot"`` — снимок ``capture-tasks``;
    * ``schema == "horsec-yg-task-snapshot/1"`` — исходный снимок с сырыми
      карточками YouGile (не перезаписывается).

    Возвращает dict снимка либо None: файл не tasks-снимок (обычный
    meeting-снимок обрабатывается ``SnapshotSource``). Разбор строгий: при
    NaN/±Infinity или переполнении float ``NonFiniteJSONError`` не глушится,
    а доходит до границы ошибок CLI (P1 Q6).
    """
    try:
        head = _strict_json_loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(head, dict):
        return None
    if head.get("kind") == TASKS_SNAPSHOT_KIND or head.get("schema") == RAW_TASKS_SNAPSHOT_SCHEMA:
        return head
    return None


def _task_from_tasks_snapshot(raw: dict) -> Task:
    """Карточка из tasks-снимка ``capture-tasks`` (ТЗ Q5 §B → §E, replay без сети).

    raw непустой: сам факт записи в снимок — свидетельство, что карточка
    получена от источника (иначе пустой assignedUserIds читался бы как
    «не получено» и все нативные назначения падали бы в SOURCE_INCOMPLETE).
    """
    return Task(
        uuid=str(raw["uuid"]),
        public_id=raw.get("public_id"),
        title=raw.get("title"),
        column_id=raw.get("column_id"),
        completed=raw.get("completed"),
        archived=raw.get("archived"),
        assignee_user_ids=tuple(
            (
                raw.get("assignee_user_ids")
                if "assignee_user_ids" in raw
                else raw.get("assigned_user_ids")
            )
            or ()
        ),
        stickers=dict(raw.get("stickers") or {}),
        url=raw.get("url"),
        raw={"from_snapshot": True},
    )


class _TasksSnapshotSource:
    """Источник задач поверх сохранённого tasks-снимка (ТЗ Q5 §B/§E).

    Даёт только то, что записано в снимке; никакой сети и никакого fallback.
    completeness/total/pages — из провенанса снимка. ``real_data`` — True
    для снимков реального YouGile (закрытые права на артефакты).
    """

    def __init__(self, snapshot: dict):
        self.snapshot = snapshot
        raw_items = snapshot.get("tasks") or snapshot.get("items") or []
        if snapshot.get("kind") == TASKS_SNAPSHOT_KIND:
            self.source_kind = TASKS_SNAPSHOT_KIND
            self.items = [_task_from_tasks_snapshot(r) for r in raw_items]
        else:
            self.source_kind = "raw_tasks_snapshot"
            # тот же нормализатор, что и в живом источнике (ТЗ: адаптировать
            # существующие алгоритмы, не заменять)
            self.items = [normalize_task(dict(r), source_name="snapshot") for r in raw_items]
        origin = snapshot.get("data_origin") or snapshot.get("origin")
        self.real_data = origin in ("mcp", "real_yougile")
        self.origin = "real_yougile" if self.real_data else self.source_kind

    def list_open_tasks(self) -> Result:
        return Result(
            items=list(self.items),
            complete=bool(self.snapshot.get("page_complete")),
            total=self.snapshot.get("total") or self.snapshot.get("total_items"),
            pages=int(self.snapshot.get("pages") or 0),
            raw_pages=[],
        )


def _open_tasks_source(args: argparse.Namespace):
    """Источник задач для plan-surveys/simulate-summary.

    tasks-снимок (Q5 §B) распознаётся до ``_open_source``: это не
    meeting-снимок, ``SnapshotSource.from_file`` его отклоняет. Ошибка
    источника — код выхода, а не трейсбек.
    """
    snap_file = getattr(args, "snapshot", None)
    tasks_snap = _read_tasks_snapshot_file(snap_file) if snap_file else None
    if tasks_snap is not None:
        return _TasksSnapshotSource(tasks_snap)
    return _open_source(args)


def cmd_capture_tasks(args: argparse.Namespace) -> int:
    """Снимок ВСЕХ открытых карточек целевой доски (ТЗ Q5 §B).

    --mcp: полный перечень (все колонки, включая неподходящие) с
    пагинацией; --snapshot <file>: чтение сохранённого tasks-снимка без
    сети (kind распознаётся ДО _open_source, чтобы tasks-снимок не попадал
    в meeting-схему); checksum снимка проверяется повторным подсчётом.
    Никакого fallback MCP->синтетика. Файл 0600 с момента создания,
    каталог 0700, запись атомарная, существующий снимок не
    перезаписывается; провенанс (collected_at/data_origin/checksum)
    сохраняется из исходного снимка.
    """
    outdir_arg = getattr(args, "out", None)
    if not outdir_arg:
        print("capture-tasks requires --out DIR (protected output directory)")
        return EXIT_VALIDATION
    try:
        from commune_secretary.yougile.snapshots import content_sha256

        tasks_snap = None
        snap_file = getattr(args, "snapshot", None)
        if snap_file and not getattr(args, "mcp", False):
            tasks_snap = _read_tasks_snapshot_file(snap_file)
        if tasks_snap is not None:
            # replay tasks-снимка без сети и без _open_source (ТЗ Q5 §B)
            body = {
                "data_origin": tasks_snap.get("data_origin") or "snapshot",
                "tasks": tasks_snap.get("tasks") or [],
                "stickers": tasks_snap.get("stickers") or [],
            }
            checksum = content_sha256(body)
            if tasks_snap.get("checksum") not in (None, checksum):
                print("VALIDATION_ERROR: tasks snapshot checksum mismatch")
                return EXIT_VALIDATION
            payload = {
                "kind": "surveys_tasks_snapshot",
                "schema_version": TASKS_SNAPSHOT_SCHEMA,
                "config_version": CORE_VERSION,
                # провенанс исходного снимка сохраняется, не время replay
                "collected_at": tasks_snap.get("collected_at"),
                "page_complete": bool(tasks_snap.get("page_complete")),
                "total": tasks_snap.get("total"),
                "pages": int(tasks_snap.get("pages") or 0),
                "checksum": checksum,
                **body,
            }
            tasks_count = len(payload["tasks"])
            origin = payload["data_origin"]
        else:
            src = _open_source(args)
            if src is None:
                print("choose exactly one source: --mcp | --snapshot <file>")
                return EXIT_VALIDATION
            if isinstance(src, MCPSource):
                src.initialize()
                res = src.list_open_tasks()
                payload = _tasks_snapshot_payload(
                    origin="real_yougile",
                    tasks=list(res.items),
                    stickers=list(src.list_stickers().items),
                    page_complete=bool(res.complete),
                    total=res.total,
                    pages=res.pages,
                )
            elif isinstance(src, SnapshotSource) and snap_file:
                # meeting-снимок загружен, но это не tasks-снимок (ТЗ Q5 §B):
                # capture-tasks работает только со своим снимком
                print("VALIDATION_ERROR: not a surveys tasks snapshot")
                return EXIT_VALIDATION
            else:
                print("capture-tasks requires --mcp or --snapshot <file> (no synthetic fallback)")
                return EXIT_VALIDATION
            tasks_count = len(payload["tasks"])
            origin = payload["data_origin"]
        outdir = Path(outdir_arg)
        outdir.mkdir(parents=True, exist_ok=True)
        os.chmod(outdir, 0o700)
        ts = (
            (payload["collected_at"] or "").replace("-", "").replace(":", "").replace("+00:00", "Z")
        )
        name = f"surveys-tasks-{ts}.json"
        path = _validate_out_path(outdir, name)
        if path.exists():
            # новая версия = новый файл; перезапись снимка запрещена (ТЗ Q5 §B)
            print(f"VALIDATION_ERROR: snapshot already exists: {path}")
            return EXIT_VALIDATION
        _write(path, _json_dumps(payload))
        print(f"tasks captured: {tasks_count}; origin: {origin}")
        print(
            f"page_complete: {payload['page_complete']}; total: {payload['total']}; pages: {payload['pages']}"
        )
        print(f"checksum: {payload['checksum']}")
        print(f"artifacts: {path}")
        return EXIT_OK
    except ValueError as e:
        print(f"VALIDATION_ERROR: {_safe_err(e)}")
        return EXIT_VALIDATION
    except Exception as e:  # noqa: BLE001
        print(f"capture-tasks failed: {_safe_err(e)}")
        return EXIT_SOURCE_ERROR


def _plan_payload(plan: SurveyPlan) -> dict:
    """Машинный артефакта плана (ТЗ Q5 §E–F): dry_run, провенанс, действия UI."""
    from commune_secretary.surveys.planning import ANSWER_ACTIONS

    return {
        "kind": "surveys_plan",
        "cycle_id": plan.cycle_id,
        "plan_version": plan.version,
        "meeting_date": plan.meeting_date,
        "status": plan.status,
        "dry_run": plan.dry_run,
        "actual_delivery": plan.actual_delivery,
        "rules_version": plan.rules_version,
        "snapshot_checksum": plan.snapshot_checksum,
        "roster_version": plan.roster_version,
        "collected_at": plan.collected_at,
        "actions": {
            "statuses": list(ANSWER_ACTIONS),
            "comment": True,
        },
        "recipient_index": plan.recipient_index,
        "selection_rows": plan.selection_rows,
        "items": [
            {
                "task_uuid": i.task_uuid,
                "public_id": i.public_id,
                "title": i.title,
                "column": i.column_title,
                "url": i.url,
                "selection_code": i.selection_code,
                "assignments": [
                    {
                        "raw_source": a.raw_source,
                        "source_kind": a.source_kind,
                        "identity_status": a.identity_status,
                        "tg_user_id": a.tg_user_id,
                        "admitted": a.admitted,
                        "can_dm": a.can_dm,
                        "delivery_eligible": a.delivery_eligible,
                        "excluded_reason": a.excluded_reason,
                    }
                    for a in i.assignments
                ],
            }
            for i in plan.items
        ],
        "unmapped_report": plan.unmapped_report,
        "excluded": plan.excluded,
        "diagnostics": plan.diagnostics,
    }


def _write_plan_artifacts(outdir: Path, plan: SurveyPlan, planner: SurveyPlanner) -> list[Path]:
    """plan.json + drafts/recipient-NNN.md (ТЗ Q5 §E–F); приватная карта внутри плана."""
    from commune_secretary.yougile.snapshots import content_sha256

    docs, _ready = planner.build_recipient_documents(plan)
    payload = _plan_payload(plan)
    plan_body = {k: v for k, v in payload.items() if k != "checksum"}
    payload["checksum"] = content_sha256(plan_body)
    # строгая сериализация до побочных записей (P1 Q6): невалидный payload
    # не создаёт ни plan.json, ни пустого drafts/
    serialized_plan = _json_dumps(payload)
    ddir = outdir / "drafts"
    if not ddir.exists():
        ddir.mkdir(parents=True, exist_ok=True)
        os.chmod(ddir, 0o700)
    written = []
    _write(outdir / "plan.json", serialized_plan)
    written.append(outdir / "plan.json")
    for name, text in docs.items():
        _write(ddir / name, text)
        written.append(ddir / name)
    return written


def cmd_plan_surveys(args: argparse.Namespace) -> int:
    """План опросов из источника задач (ТЗ §27, Q5 §E–F)."""
    try:
        src = _open_tasks_source(args)
    except NonFiniteJSONError as e:
        print(f"VALIDATION_ERROR: {_safe_err(e)}")
        return EXIT_VALIDATION
    except Exception as e:  # noqa: BLE001 — ошибка источника = код выхода, не трейсбек
        print(f"plan-surveys failed: {_safe_err(e)}")
        return EXIT_SOURCE_ERROR
    if src is None:
        print("choose exactly one source: --mcp | --snapshot <file> | --synthetic")
        return EXIT_VALIDATION
    try:
        from commune_secretary.surveys.identity import IdentityResolver
        from commune_secretary.surveys.planning import SurveyPlanner

        roster, roster_diag = _load_roster(args)
        yougile_user_map = _load_youglie_map(args)
        resolver = IdentityResolver(roster, yougile_user_map=yougile_user_map)
        from commune_secretary.clock import SystemClock

        planner = SurveyPlanner(resolver=resolver)
        cycle = _meeting_date(args) or SystemClock().moscow_now().date().isoformat()
        if isinstance(src, MCPSource):
            src.initialize()
            origin = "real_yougile"
            res = src.list_open_tasks()
        else:
            res = src.list_open_tasks()
            origin = getattr(src, "origin", None) or getattr(src, "source_kind", "synthetic")
        tasks = list(res.items)
        stickers = list(src.list_stickers().items) if isinstance(src, MCPSource) else []
        plan, _sel = planner.build_plan(
            tasks,
            cycle_id=f"c-{cycle}",
            meeting_date=cycle,
            collected_at=SystemClock().now().isoformat(),
            roster_version=getattr(args, "roster", None),
            # checksum корпуса задач: тот же подсчёт, что в снимке (ТЗ Q5 §E)
            snapshot_checksum=_tasks_corpus_checksum(origin, tasks, stickers),
            page_complete=bool(res.complete),
        )
        for d in roster_diag:
            plan.diagnostics.append(d)
        outdir = Path(args.out) if args.out else Path("surveys")
        err = _secure_outdir(outdir, real_data=origin == "real_yougile")
        if err is not None:
            return err
        written = _write_plan_artifacts(outdir, plan, planner)
        ready_count = len(plan.recipient_index)
        print(f"plan items: {len(plan.items)}; recipients: {ready_count}; artifacts: {outdir}")
        print(f"plan checksum: {plan.snapshot_checksum or ''}")
        print(f"selection rows: {len(plan.selection_rows)}; excluded: {len(plan.excluded)}")
        del written
        return EXIT_OK
    except ValueError as e:
        print(f"VALIDATION_ERROR: {_safe_err(e)}")
        return EXIT_VALIDATION
    except Exception as e:  # noqa: BLE001
        print(f"plan-surveys failed: {_safe_err(e)}")
        return EXIT_SOURCE_ERROR


# ожидаемый статус получателя по сценарию §11.3 (для expected_projection)
_SCENARIO_EXPECTED_STATUS = {
    "s01_dry_run": "not_polled",
    "s02_all_answered": "answered",
    "s03_no_responses": "no_response",
    "s04_partial": "partially_answered",
    "s05_answer_without_delivery": "not_polled",
    "s06_delivery_failed": "not_polled",
    "s07_delivery_unknown": "not_polled",
}


def cmd_simulate_summary(args: argparse.Namespace) -> int:
    """Моделирование сводки (ТЗ §19/§23, Q5 §G): план + синтетический сценарий.

    Ответы и доставки только синтетические; real_telegram_calls=0 — никакой
    сети. Сценарий выбирается явно (--scenario), сухой прогон без
    моделирования доставки даёт все prepared и статус not_polled.
    """
    try:
        src = _open_tasks_source(args)
    except NonFiniteJSONError as e:
        print(f"VALIDATION_ERROR: {_safe_err(e)}")
        return EXIT_VALIDATION
    except Exception as e:  # noqa: BLE001 — ошибка источника = код выхода, не трейсбек
        print(f"simulate-summary failed: {_safe_err(e)}")
        return EXIT_SOURCE_ERROR
    if src is None:
        print("choose exactly one source: --mcp | --snapshot <file> | --synthetic")
        return EXIT_VALIDATION
    try:
        from commune_secretary.surveys.identity import IdentityResolver
        from commune_secretary.surveys.planning import ANSWER_ACTIONS, SurveyPlanner
        from commune_secretary.surveys.summary import (
            aggregate_recipient,
            build_scenario_facts,
        )
        from commune_secretary.yougile.snapshots import content_sha256

        roster, roster_diag = _load_roster(args)
        yougile_user_map = _load_youglie_map(args)
        resolver = IdentityResolver(roster, yougile_user_map=yougile_user_map)
        planner = SurveyPlanner(resolver=resolver)
        cycle = _meeting_date(args) or "cycle"
        scenario = getattr(args, "scenario", None) or "s01_dry_run"
        if isinstance(src, MCPSource):
            src.initialize()
            origin = "real_yougile"
            res = src.list_open_tasks()
        else:
            res = src.list_open_tasks()
            origin = getattr(src, "origin", None) or getattr(src, "source_kind", "synthetic")
        tasks = list(res.items)
        plan, _sel = planner.build_plan(
            tasks,
            cycle_id=f"c-{cycle}",
            meeting_date=cycle,
            roster_version=getattr(args, "roster", None),
            page_complete=bool(res.complete),
        )
        for d in roster_diag:
            plan.diagnostics.append(d)
        facts_by_recipient, events = build_scenario_facts(plan, scenario)
        projections: dict[str, dict] = {}
        for tg_id, rows in sorted(facts_by_recipient.items()):
            projections[str(tg_id)] = aggregate_recipient(tuple(rows))
        plan_payload = _plan_payload(plan)
        plan_checksum = content_sha256({k: v for k, v in plan_payload.items() if k != "checksum"})
        outdir = Path(args.out) if args.out else Path("research/yougile-core/summaries")
        # реальные данные (tg id) требуют защищённого каталога (ТЗ Q3 §D)
        err = _secure_outdir(outdir, real_data=origin == "real_yougile")
        if err is not None:
            return err
        payload = {
            "kind": "surveys_summary_simulation",
            "cycle_id": plan.cycle_id,
            "scenario_id": scenario,
            "data_origin": origin,
            "responses_synthetic": True,
            "deliveries_synthetic": True,
            "real_telegram_calls": 0,
            "plan_checksum": plan_checksum,
            "actions": {"statuses": list(ANSWER_ACTIONS), "comment": True},
            "input_events": events,
            "expected_projection": {
                str(tg_id): {
                    "status": _SCENARIO_EXPECTED_STATUS.get(scenario, "not_polled"),
                    "expected": len(rows),
                }
                for tg_id, rows in sorted(facts_by_recipient.items())
            },
            "actual_projection": projections,
            "diagnostics": plan.diagnostics,
        }
        path = outdir / "summary.json"
        _write(path, _json_dumps(payload))
        print(f"scenario: {scenario}; recipients: {len(facts_by_recipient)}; artifacts: {outdir}")
        print(f"real_telegram_calls: 0; plan checksum: {plan_checksum[:12]}")
        return EXIT_OK
    except ValueError as e:
        print(f"VALIDATION_ERROR: {_safe_err(e)}")
        return EXIT_VALIDATION
    except Exception as e:  # noqa: BLE001
        print(f"simulate-summary failed: {_safe_err(e)}")
        return EXIT_SOURCE_ERROR


def _load_roster(args: argparse.Namespace):
    """Реестр: --roster <файл> (JSON из защищённого экспорта §17) или пустой.

    Q5 §C: permissive defaults убраны. Отсутствующее/неизвестное
    membership_state НЕ становится active (остаётся None = unknown);
    отсутствующее can_dm НЕ становится True (None = unknown: нет
    сохранённого свидетельства). Дубликат tg_user_id с конфликтующими
    данными не разрешается выбором последнего: конфликт сохраняется,
    получатель не допускается (admission-поля нейтрализуются). Записи без
    ID — несопоставленные в диагностике. Синтетический реестр — только при
    явном --synthetic (§23, без неявного fallback).

    Возвращает (members, diagnostics: list[dict]).
    """
    roster_path = getattr(args, "roster", None)
    if roster_path:
        data = json.loads(Path(roster_path).read_text(encoding="utf-8"))
        members = data.get("members") if isinstance(data, dict) else data
        out: list = []
        diagnostics: list[dict] = []
        by_id: dict[object, dict] = {}
        for i, m in enumerate(members or []):
            mv = m if isinstance(m, dict) else {}

            class _M:
                pass

            obj = _M()
            obj.tg_user_id = mv.get("tg_user_id")
            obj.display_name = mv.get("display_name")
            nv = mv.get("name_variants") or []
            obj.all_names = nv if isinstance(nv, list) else []
            # строго: отсутствующее/неизвестное состояние — None (не active)
            obj.membership_state = mv.get("membership_state")
            # строго: отсутствующее can_dm — None (не True)
            obj.can_dm = mv.get("can_dm")
            if obj.tg_user_id is None:
                diagnostics.append(
                    {
                        "code": "ROSTER_ENTRY_WITHOUT_ID",
                        "index": i,
                        "display_name": obj.display_name,
                        "message": "roster entry without tg_user_id: unmatched",
                    }
                )
                out.append(obj)
                continue
            prev = by_id.get(obj.tg_user_id)
            if prev is not None:
                raw_variants = nv if isinstance(nv, list) else []
                conflict_fields = [
                    f
                    for f in ("display_name", "membership_state", "can_dm", "name_variants")
                    if prev[f] != mv.get(f)
                    and not (f == "name_variants" and prev[f] == raw_variants)
                ]
                if conflict_fields:
                    # конфликт не разрешается выбором последнего: получатель
                    # не допускается (состояние/допуск нейтрализуются)
                    diagnostics.append(
                        {
                            "code": "ROSTER_DUPLICATE_CONFLICT",
                            "tg_user_id": obj.tg_user_id,
                            "fields": conflict_fields,
                            "message": "duplicate tg_user_id with conflicting data",
                        }
                    )
                    prev_obj = prev["_obj"]
                    prev_obj.membership_state = None
                    prev_obj.can_dm = None
                    continue
                continue  # идентичный дубль — одна запись
            by_id[obj.tg_user_id] = {
                "display_name": mv.get("display_name"),
                "membership_state": mv.get("membership_state"),
                "can_dm": mv.get("can_dm"),
                "name_variants": nv if isinstance(nv, list) else [],
                "_obj": obj,
            }
            out.append(obj)
        return out, diagnostics
    if getattr(args, "synthetic", False):
        from commune_secretary.experimental.fixtures import synthetic_roster

        return list(synthetic_roster()), []
    return [], []  # без реестра: все имена остаются несопоставленными (§26.4)


def _load_youglie_map(args: argparse.Namespace) -> dict[str, int]:
    """Карта YouGile UUID -> Telegram ID (ТЗ Q5 §C): --yougile-map <file>.

    Отсутствующая карта = пустая: без auto-match по именам. Нечислительный
    tg id в карте — запись отбрасывается (не догадка).
    """
    path = getattr(args, "yougile_map", None)
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    out: dict[str, int] = {}
    for k, v in data.items():
        if isinstance(v, int) and not isinstance(v, bool):
            out[str(k)] = v
    return out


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
    sp = sub.add_parser("check-auth", help="verify YOUGILE MCP authorization (no secrets printed)")
    sp = sub.add_parser("list-tools", help="list discovered MCP tools (real names + schemas)")
    sp = sub.add_parser("inspect-source", help="read-only source availability check")
    common(sp)
    sp = sub.add_parser("capture-meeting", help="capture meeting snapshot via MCP")
    common(sp)
    # Y4 шаг 2: окно собрания обязательно, с часовым поясом; порядок since<=until
    sp.add_argument("--meeting-start", help="meeting start, ISO with timezone (required)")
    sp.add_argument(
        "--publication-boundary", help="publication boundary, ISO with timezone (required)"
    )
    sp.add_argument("--prehistory-days", type=int, default=7, help="prehistory depth (default 7)")
    sp = sub.add_parser("capture-tasks", help="capture open tasks snapshot to JSON")
    common(sp)
    sp = sub.add_parser("reconstruct-meeting", help="full meeting experiment (TZ 29.1)")
    common(sp)
    # ТЗ Q2 §4.7: partial при --require-complete — код валидационной ошибки;
    # failed — всегда ненулевой код
    sp.add_argument(
        "--require-complete",
        action="store_true",
        help="exit with validation error unless reconstruction is complete",
    )
    sp = sub.add_parser("validate-snapshot", help="checksum/schema/secrets validation")
    sp.add_argument("snapshot")
    sp = sub.add_parser("plan-surveys", help="survey plan from open tasks (TZ 27)")
    common(sp)
    sp.add_argument("--roster", help="JSON roster file (protected export, TZ 17)")
    sp.add_argument(
        "--yougile-map", help="JSON map YouGile UUID -> Telegram ID (Q5 C, protected export)"
    )
    sp = sub.add_parser("simulate-summary", help="build summary with synthetic answers (TZ 19)")
    common(sp)
    sp.add_argument("--roster", help="JSON roster file (protected export, TZ 17)")
    sp.add_argument(
        "--yougile-map", help="JSON map YouGile UUID -> Telegram ID (Q5 C, protected export)"
    )
    sp.add_argument(
        "--scenario",
        default="s01_dry_run",
        help="synthetic scenario id (Q5 G: s01_dry_run..s07_delivery_unknown)",
    )
    return p


def main(argv: list[str] | None = None, env: dict | None = None) -> int:
    import os

    e = env if env is not None else os.environ
    # токен передаётся только через окружение процесса или защищённый файл
    # (~/.config/horsec/yougile.env); процессное окружение приоритетно (§6.2–6.3)
    _load_secret_env(e)
    parser = build_parser(e)
    args = parser.parse_args(argv)
    # токен передаётся только через окружение процесса; CLI его не читает сам
    args.env = e
    handlers = {
        "doctor": cmd_doctor,
        "check-auth": cmd_check_auth,
        "list-tools": cmd_list_tools,
        "inspect-source": cmd_inspect_source,
        "capture-meeting": cmd_capture_meeting,
        "capture-tasks": cmd_capture_tasks,
        "reconstruct-meeting": cmd_reconstruct_meeting,
        "validate-snapshot": cmd_validate_snapshot,
        "plan-surveys": cmd_plan_surveys,
        "simulate-summary": cmd_simulate_summary,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
