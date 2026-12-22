"""Локальные обслуживающие операции контура YouGile (запускает владелец/администратор)."""

from __future__ import annotations

import argparse
import asyncio
import json

from .clock import SystemClock
from .config import Settings
from .storage import Repo, backup_db, connect
from .tg.api import BotApi
from .yougile_pilot import YougilePilot
from .yougile_whois import revoke_and_reconcile


async def _run(settings: Settings, args: argparse.Namespace) -> dict:
    admin_id = int(getattr(settings, "admin_user_id", 0) or 0)
    if admin_id <= 0:
        raise SystemExit("SECRETARY_ADMIN_USER_ID is not configured")
    before = backup_db(settings.db_path)
    api = BotApi(settings.bot_token)
    repo = Repo(connect(settings.db_path))
    try:
        pilot = YougilePilot(repo, api, settings, SystemClock())
        if args.command == "revoke-whois":
            result = await revoke_and_reconcile(
                pilot,
                int(args.request_id),
                expected_chosen_id=int(args.expected_chosen_id),
                actor_id=int(settings.admin_user_id or 0),
                reason=args.reason,
                now=SystemClock().now(),
                reconcile=not args.no_reconcile,
            )
            return {"backup": str(before) if before is not None else None, "result": result}
        raise SystemExit("unknown command")
    finally:
        await api.aclose()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="yougile-maintenance")
    sub = parser.add_subparsers(dest="command", required=True)
    rv = sub.add_parser("revoke-whois")
    rv.add_argument("--request-id", type=int, required=True)
    rv.add_argument("--expected-chosen-id", type=int, required=True)
    rv.add_argument("--reason", required=True)
    rv.add_argument("--no-reconcile", action="store_true")
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    result = asyncio.run(_run(settings, args))
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":  # pragma: no cover
    main()
