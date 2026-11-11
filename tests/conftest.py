"""Общие фикстуры pytest."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from commune_secretary.clock import FakeClock
from commune_secretary.domain import Member
from commune_secretary.storage import Repo, connect
from tests.fake_env import FakeApi, mk_member

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture()
def tmp_repo(tmp_path: Path) -> Repo:
    return Repo(connect(str(tmp_path / "test.db")))


@pytest.fixture()
def clock() -> FakeClock:
    # стартуем в нейтральную точку: среда днём (внутри цикла, далеко от границ)
    return FakeClock(_dt(2026, 1, 7, 12, 0))


@pytest.fixture()
def api() -> FakeApi:
    return FakeApi()


@pytest.fixture()
def members(tmp_repo: Repo) -> list[Member]:
    out = []
    for uid, name, uname in [
        (5001, "Ян", "yan"),
        (5002, "Влад", "vlad"),
        (5003, "Яся", "yasya"),
        (5004, "Марк", "mark"),
        (5005, "Лиза", "liza"),
    ]:
        m = mk_member(uid, name, uname)
        tmp_repo.upsert_member(m, datetime.now(tz=UTC))
        out.append(m)
    return out


def _dt(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
    from zoneinfo import ZoneInfo

    from commune_secretary.clock import DEFAULT_TZ

    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo(DEFAULT_TZ))


def read_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")
