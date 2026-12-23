"""Synthetic regression tests for Codex review findings #10–#14 (zone D)."""

from __future__ import annotations

import pytest

from commune_secretary.meeting.digest import evidence_from_question, semantic_check
from commune_secretary.meeting.models import (
    Decision,
    DecisionKind,
    Question,
    TaskCard,
)
from commune_secretary.meeting.readable import html_to_readable
from commune_secretary.publication_adapter import SourceRecord, validate_digest
from commune_secretary.yougile.models import MeetingPage
from tests.fake_env import FakeApi, TelegramError
from tests.test_yougile_pilot import FakeSource, make_pilot, msk

PAGE_HEADER = (
    "Ведущий собрания: Вед\nПрисутствуют: Участ\n"
    "Начало собрания: 21:52\nКонец собрания: 00:30\n\n---\n\n"
)


def _page(body: str) -> MeetingPage:
    return MeetingPage(
        page_uuid="p-zone-d", title="Собрание 22.12.2026", content_markdown=PAGE_HEADER + body
    )


def test_zone_d_html_to_readable_separates_adjacent_table_cells():
    assert html_to_readable("<td>12</td><td>34</td>") == "12 34"
    table = html_to_readable("<table><tr><td>12</td><td>34</td><th>56</th></tr></table>")
    assert "12 34 56" in table
    assert "1234" not in table


def test_zone_d_historical_decision_wins_over_unknown_duplicate_text():
    text = "Закупить краску для стен."
    card = TaskCard(
        task_uuid="11111111-1111-4111-8111-111111111111",
        public_id="SYN-1",
        title="Ремонт",
        description=text,
    )
    question = Question(
        card=card,
        decisions=[
            Decision(
                text=text,
                source_type="description",
                belongs_to="historical",
                kind=DecisionKind.HISTORICAL,
                recorded_date="10.01",
            )
        ],
        decision_kind=DecisionKind.DATE_UNKNOWN,
    )
    evidence = evidence_from_question(question, description_provenance="unknown")
    matches = [r for r in evidence if r.text == text]
    assert matches and matches[0].provenance == "historical"


def test_zone_d_semantic_check_rejects_dropped_negation():
    evidence = [
        SourceRecord(
            id="d0",
            text="Решили не покупать стол.",
            kind="explicit_record",
            provenance="current",
        )
    ]
    output = {
        "summary": "Решили покупать стол",
        "claims": [
            {
                "record_id": "d0",
                "quote": "Решили не покупать стол.",
                "kind": "current_decision",
            }
        ],
    }
    assert validate_digest(output, evidence)
    assert not semantic_check(output, evidence)


def test_zone_d_semantic_check_rejects_added_negation():
    evidence = [
        SourceRecord(
            id="d0",
            text="Решили покупать стол.",
            kind="explicit_record",
            provenance="current",
        )
    ]
    output = {
        "summary": "Решили не покупать стол",
        "claims": [
            {
                "record_id": "d0",
                "quote": "Решили покупать стол.",
                "kind": "current_decision",
            }
        ],
    }
    assert validate_digest(output, evidence)
    assert not semantic_check(output, evidence)
    matching = {
        "summary": "Решили покупать стол",
        "claims": output["claims"],
    }
    assert semantic_check(matching, evidence)


@pytest.mark.asyncio
async def test_zone_d_strict_text_row_is_not_left_prepared_when_fallback_unavailable(tmp_path):
    long_text = "длинная строка " * 5000
    src = FakeSource(pages=[_page("- [ ] Пункт 1\n\n" + long_text + "\n")])
    p, repo, _api, *_ = make_pilot(tmp_path, source=src)
    clock = p.clock

    class DeadlineApi(FakeApi):
        async def send_rich_message(self, *args, **kwargs):
            clock.set(msk(2026, 12, 23, 12, 0, 1))
            raise TelegramError(400, "Bad Request: unknown block")

    api = DeadlineApi()
    p2 = type(p)(
        repo,
        api,
        p.settings,
        clock,
        source_factory=lambda: src,
        config=p.config,
    )
    await p2.tick(msk(2026, 12, 23, 6, 0))
    row = repo.conn.execute(
        "SELECT action_key, state FROM yougile_delivery WHERE action_key LIKE '%:strict_text'"
    ).fetchone()
    assert row is not None
    assert row["state"] != "prepared"
    assert row["state"] == "not_delivered"

    # И состояние цикла not_delivered при fb not_delivered дочищает :strict_text.
    strict_key = row["action_key"]
    fallback_key = strict_key.removesuffix(":strict_text") + ":fallback"
    now_iso = "2026-12-23T09:00:00+00:00"
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_cycles SET protocol_state='not_delivered' WHERE cycle_date=?",
            (p2.cycle_date_str(),),
        )
        c.execute(
            "UPDATE yougile_delivery SET state='prepared', last_error=NULL, owner_pid=NULL,"
            " claimed_key=NULL WHERE action_key=?",
            (strict_key,),
        )
        c.execute(
            "INSERT OR REPLACE INTO yougile_delivery"
            "(action_key, cycle_date, kind, state, payload_hash, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (fallback_key, p2.cycle_date_str(), "protocol", "not_delivered", "x", now_iso, now_iso),
        )
    p2._sync_protocol_state_from_ledger(msk(2026, 12, 23, 12, 0, 2))
    settled = repo.conn.execute(
        "SELECT state FROM yougile_delivery WHERE action_key=?", (strict_key,)
    ).fetchone()
    assert settled is not None and settled["state"] == "not_delivered"
