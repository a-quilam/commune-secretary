#!/usr/bin/env python3
"""Ограниченный read-only preflight пилота YouGile (без отправок и записей в БД).

Запускается от фактического service user с окружением сервиса. Читает текущие
открытые задачи, участников из SQLite (mode=ro), строит dry-run план Q5.
Полный план сохраняется приватно (0600) вне Git; в stdout — только агрегаты
без имён, Telegram ID и сырых ответов.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from commune_secretary.clock import SystemClock
from commune_secretary.config import Settings
from commune_secretary.storage import Repo
from commune_secretary.yougile.config import YouGileConfig
from commune_secretary.yougile.mcp_source import MCPSource
from commune_secretary.yougile_pilot import YougilePilot


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--db", default=None)
    args = ap.parse_args()
    settings = Settings.from_env()
    db_path = args.db or settings.db_path
    if not db_path or not Path(db_path).exists():
        raise SystemExit("database path is not configured or missing")
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    repo = Repo(conn)
    outdir = Path(args.out_dir)
    outdir.mkdir(parents=True, exist_ok=True)
    os.chmod(outdir, 0o700)
    s = dataclasses.replace(
        settings,
        yougile_mode="shadow",
        yougile_artifacts_dir=str(outdir),
    )
    src = MCPSource.from_env()
    init = src.initialize()
    p = YougilePilot(
        repo,
        api=None,
        settings=s,
        clock=SystemClock(),
        source_factory=lambda: src,
        config=YouGileConfig(),
    )
    plan, payload = p._build_plan(datetime.now(tz=UTC))
    plan_file = outdir / "plan.preflight.json"
    fd = os.open(plan_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    # read-only проверка шапки: сколько страниц видно источнику
    pages_res = src.list_meeting_pages()
    pages = list(pages_res.items)
    from datetime import date as _date

    pilot_day = _date.fromisoformat(s.yougile_pilot_date).strftime("%d.%m.%Y")
    date_matches = [p.title for p in pages if p.title and pilot_day in p.title]
    diag_codes: dict[str, int] = {}
    for d in payload.get("diagnostics", []):
        code = str(d.get("code") or d.get("merge_code") or "DIAG")
        diag_codes[code] = diag_codes.get(code, 0) + 1
    out = {
        "checked_at_utc": datetime.now(tz=UTC).isoformat(),
        "auth": "AUTH_OK" if init is not None and src.state.initialized else "NO",
        "tools": len(src.state.tools),
        "tasks_source_complete": bool(
            payload.get("source_complete", payload.get("snapshot_checksum"))
        ),
        "counters": payload["counters"],
        "diagnostics_codes": diag_codes,
        "pages_count": len(pages),
        "pages_complete": bool(pages_res.complete),
        "pilot_date_pages": len(date_matches),
        "plan_status": payload["status"],
        "dry_run": payload["dry_run"],
        "actual_delivery": payload["actual_delivery"],
    }
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
