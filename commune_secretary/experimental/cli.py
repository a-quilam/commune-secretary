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
import os
import re
import sys
import tempfile
from collections import Counter
from collections.abc import MutableMapping
from datetime import datetime, timedelta
from pathlib import Path

from commune_secretary.meeting.diagnostics import build_diagnostics_json, build_diagnostics_markdown
from commune_secretary.meeting.models import Completeness
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.rendering import (
    _decision_lines,
    build_rich_message,
    render_markdown,
    render_rich_json,
    render_strict_text,
)
from commune_secretary.yougile.collector import MeetingCollector, event_to_snapshot
from commune_secretary.yougile.config import SourceDiagnostics, YouGileConfig
from commune_secretary.yougile.mcp_source import MCP_ENDPOINT_DEFAULT, MCPSource
from commune_secretary.yougile.snapshot_source import SnapshotSource
from commune_secretary.yougile.snapshots import SnapshotStore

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
            "agenda_at_start_complete": bool(collected.completeness.get("agenda_at_start_complete")),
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
            ),
        )
        # артефакты качества и сопоставления представлений (ТЗ Q3 §D)
        quality = _quality_report(out, _cfg(args))
        comparison = _comparison_report(out)
        _write(outdir / "quality.json", json.dumps(quality, ensure_ascii=False, indent=1))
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
        title = q.card.title or q.card.public_id or q.card.task_uuid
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


def cmd_capture_tasks(args: argparse.Namespace) -> int:
    """Снимок открытых задач доски (ТЗ §15/§23) с сохранением в файл."""
    src = _open_source(args)
    if src is None:
        print("choose exactly one source: --mcp | --snapshot <file> | --synthetic")
        return EXIT_VALIDATION
    try:
        if isinstance(src, MCPSource):
            src.initialize()
            origin = "real_yougile"
        else:
            origin = getattr(src, "source_kind", "synthetic")
        tasks = list(src.list_open_tasks().items)
        stickers = list(src.list_stickers().items)
        outdir = Path(args.out) if args.out else Path("research/yougile-core/tasks")
        outdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "data_origin": origin,
            "tasks": [_task_json(t) for t in tasks],
            "stickers": [
                {"uuid": s.uuid, "title": s.title, "value_type": getattr(s, "value_type", None)}
                for s in stickers
            ],
        }
        path = outdir / "open_tasks.json"
        _write(path, json.dumps(payload, ensure_ascii=False, indent=1))
        print(f"tasks captured: {len(tasks)}; origin: {origin}; artifacts: {path}")
        return EXIT_OK
    except Exception as e:  # noqa: BLE001
        print(f"capture-tasks failed: {_safe_err(e)}")
        return EXIT_SOURCE_ERROR


def _task_json(t) -> dict:
    return {
        "uuid": t.uuid,
        "public_id": t.public_id,
        "title": t.title,
        "completed": t.completed,
        "archived": getattr(t, "archived", None),
        "column_id": t.column_id,
        "stickers": t.stickers,
        "assigned_user_ids": getattr(t, "assigned_user_ids", None),
        "url": getattr(t, "url", None),
    }


def cmd_simulate_summary(args: argparse.Namespace) -> int:
    """Моделирование сводки (ТЗ §19/§23): план опросов + синтетические ответы.

    Ответы только синтетические и явно маркированные (synthetic=True,
    §19): настоящая доставка Telegram на этом этапе не выполняется.
    """
    src = _open_source(args)
    if src is None:
        print("choose exactly one source: --mcp | --snapshot <file> | --synthetic")
        return EXIT_VALIDATION
    try:
        from commune_secretary.surveys.identity import IdentityResolver
        from commune_secretary.surveys.models import AnswerState, Response
        from commune_secretary.surveys.planning import SurveyPlanner
        from commune_secretary.surveys.summary import SummaryBuilder, render_summary_text

        roster = _load_roster(args)
        planner = SurveyPlanner(resolver=IdentityResolver(roster))
        cycle = _meeting_date(args) or "cycle"
        if isinstance(src, MCPSource):
            src.initialize()
            origin = "real_yougile"
        else:
            origin = getattr(src, "source_kind", "synthetic")
        tasks = list(src.list_open_tasks().items)
        plan, _sel = planner.build_plan(tasks, cycle_id=f"c-{cycle}")
        # синтетические ответы: по одному на каждого RESOLVED-получателя,
        # покрывают все его поручения (сценарий «все ответили», §19)
        responses = [
            Response(
                task_uuid=i.task_uuid,
                person=p,
                state=AnswerState.ANSWERED,
                comment="(синтетический ответ — сценарий все-ответили)",
                plan_version=plan.version,
                synthetic=True,
            )
            for i in plan.items
            for p in i.assignees
            if p.status.value == "resolved"
        ]
        summary = SummaryBuilder().build(plan, responses)
        outdir = Path(args.out) if args.out else Path("research/yougile-core/summaries")
        outdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "cycle_id": summary.cycle_id,
            "data_origin": origin,
            "responses_synthetic": True,
            "answered": summary.answered,
            "partially": summary.partially,
            "no_response": summary.no_response,
            "not_polled": summary.not_polled,
            "rows": summary.rows,
        }
        path = outdir / "summary.json"
        _write(path, json.dumps(payload, ensure_ascii=False, indent=1))
        _write(outdir / "summary.txt", render_summary_text(summary))
        print(f"summary rows: {len(summary.rows)}; artifacts: {outdir}")
        return EXIT_OK
    except Exception as e:  # noqa: BLE001
        print(f"simulate-summary failed: {_safe_err(e)}")
        return EXIT_SOURCE_ERROR


def _load_roster(args: argparse.Namespace):
    """Реестр: --roster <файл> (JSON из защищённого экспорта §17) или пустой.

    Синтетический реестр используется только при явном --synthetic (§23:
    синтетический режим выбирается явно, без неявного fallback).
    """
    roster_path = getattr(args, "roster", None)
    if roster_path:
        data = json.loads(Path(roster_path).read_text(encoding="utf-8"))
        members = data.get("members") if isinstance(data, dict) else data
        out = []
        for m in members or []:
            mv = m if isinstance(m, dict) else {}

            class _M:
                pass

            obj = _M()
            obj.tg_user_id = mv.get("tg_user_id")
            obj.display_name = mv.get("display_name")
            nv = mv.get("name_variants") or []
            obj.all_names = nv if isinstance(nv, list) else []
            obj.membership_state = mv.get("membership_state", "active")
            obj.can_dm = mv.get("can_dm", True)
            out.append(obj)
        return out
    if getattr(args, "synthetic", False):
        from commune_secretary.experimental.fixtures import synthetic_roster

        return synthetic_roster()
    return []  # без реестра: все имена остаются несопоставленными (§26.4)


def cmd_plan_surveys(args: argparse.Namespace) -> int:
    """План опросов из источника задач (ТЗ §25, §27)."""
    src = _open_source(args)
    if src is None:
        print("choose exactly one source: --mcp | --snapshot <file> | --synthetic")
        return EXIT_VALIDATION
    try:
        from commune_secretary.surveys.identity import IdentityResolver
        from commune_secretary.surveys.planning import SurveyPlanner

        roster = _load_roster(args)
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
        print(f"plan-surveys failed: {_safe_err(e)}")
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
    sp = sub.add_parser("simulate-summary", help="build summary with synthetic answers (TZ 19)")
    common(sp)
    sp.add_argument("--roster", help="JSON roster file (protected export, TZ 17)")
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
