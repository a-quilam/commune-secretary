"""Synthetic tests for meeting.digest (mandate 0.2.5, card 3/5).

All ids, names and sums are invented; no real protocol data.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat

from commune_secretary.meeting.digest import (
    DigestCache,
    DigestResult,
    build_digest,
    digest_content_key,
    evidence_from_card,
    evidence_from_change,
    evidence_from_question,
    evidence_from_text,
    extractive_digest,
    semantic_check,
)
from commune_secretary.meeting.models import (
    Decision,
    DecisionKind,
    Question,
    TaskCard,
)
from commune_secretary.protocol_core import records
from commune_secretary.publication_adapter import SourceRecord, validate_digest

SYN_DESC_CURRENT = (
    "Решение: Выделить 1000₽ на полив газона.\n\n"
    "Обсудили график работ и ответственного."
)
SYN_DESC_OLD = "Решение: Закупить 2000₽ краски в прошлом месяце."


def _ev_current() -> list[SourceRecord]:
    return [
        SourceRecord(id="title", text="Полив газона", kind="context", provenance="current"),
        SourceRecord(
            id="d0",
            text="Решение: Выделить 1000₽ на полив газона.",
            kind="explicit_record",
            provenance="current",
        ),
    ]


def _ev_full() -> list[SourceRecord]:
    return [
        SourceRecord(id="title", text="Полив газона", kind="context", provenance="current"),
        SourceRecord(
            id="d0",
            text="Решение: Выделить 1000₽ на полив газона.",
            kind="explicit_record",
            provenance="current",
        ),
        SourceRecord(
            id="d1",
            text="Возможно, перенести полив на вечер.",
            kind="tentative",
            provenance="current",
        ),
        SourceRecord(
            id="d2",
            text="Бюджет: 2000₽ на инструмент.",
            kind="context",
            provenance="current",
        ),
    ]


class FakeLLM:
    def __init__(self, response: str | None = None, *, exc: Exception | None = None, hang: bool = False):
        self.response = response
        self.exc = exc
        self.hang = hang
        self.calls: list[tuple[str, str]] = []

    async def complete_json(self, *, system: str, user: str) -> str:
        self.calls.append((system, user))
        if self.hang:
            # имитация зависшего LLM: ожидание без реального sleep (hygiene)
            await asyncio.Event().wait()
        if self.exc is not None:
            raise self.exc
        assert self.response is not None
        return self.response


# ---------------------------------------------------------------------------
# evidence building from protocol_core
# ---------------------------------------------------------------------------


def test_evidence_from_records_and_text_are_deterministic():
    a = evidence_from_text(SYN_DESC_CURRENT, provenance="current")
    b = evidence_from_text(SYN_DESC_CURRENT, provenance="current")
    assert a == b
    assert [r.id for r in a] == ["r0", "r1"]
    assert all(r.provenance == "current" for r in a)
    assert len(records(SYN_DESC_CURRENT)) == len(a)


def test_evidence_from_change_respects_before_known():
    assert evidence_from_change(None, SYN_DESC_CURRENT, before_known=False) == []
    changed = evidence_from_change(SYN_DESC_OLD, SYN_DESC_CURRENT, before_known=True)
    assert [r.text for r in changed] == [
        "Решение: Выделить 1000₽ на полив газона.",
        "Обсудили график работ и ответственного.",
    ]
    assert all(r.provenance == "current" for r in changed)


def test_evidence_from_card_marks_changed_blocks_current_and_rest_old():
    ev = evidence_from_card(
        SYN_DESC_OLD + "\n\n" + SYN_DESC_CURRENT,
        before=SYN_DESC_OLD,
        before_known=True,
        description_provenance="historical",
    )
    by_text = {r.text: r.provenance for r in ev}
    assert by_text["Решение: Закупить 2000₽ краски в прошлом месяце."] == "historical"
    assert by_text["Решение: Выделить 1000₽ на полив газона."] == "current"

    unknown = evidence_from_card(SYN_DESC_CURRENT, before_known=False, description_provenance="unknown")
    assert all(r.provenance == "unknown" for r in unknown)


def test_evidence_from_question_decision_provenance_is_not_promoted():
    card = TaskCard(
        task_uuid="11111111-1111-4111-8111-111111111111",
        public_id="AAA-1",
        title="Полив газона",
        description="Решение: Выделить 1000₽ на полив газона.",
    )
    q = Question(
        card=card,
        decisions=[
            Decision(
                text="Выделить 1000₽ на полив газона.",
                source_type="description",
                belongs_to="current",
                kind=DecisionKind.CONFIRMED_CURRENT,
                recorded_date="10.04",
            ),
            Decision(
                text="Возможно, перенести полив на вечер.",
                source_type="comment",
                belongs_to="unknown",
                kind=DecisionKind.DATE_UNKNOWN,
            ),
            Decision(
                text="Закупить 2000₽ краски в прошлом месяце.",
                source_type="description",
                belongs_to="historical",
                kind=DecisionKind.HISTORICAL,
                recorded_date="10.01",
            ),
        ],
        decision_kind=DecisionKind.CONFIRMED_CURRENT,
    )
    ev = evidence_from_question(q, description_provenance="current")
    assert ev[0].id == "title" and ev[0].text == "Полив газона"
    prov = {r.text: r.provenance for r in ev}
    assert prov["Выделить 1000₽ на полив газона."] == "current"
    assert prov["Возможно, перенести полив на вечер."] == "unknown"
    assert prov["Закупить 2000₽ краски в прошлом месяце."] == "historical"
    assert len({r.id for r in ev}) == len(ev)
    # the description retains its own verbatim block; no data is lost
    assert sum(1 for r in ev if r.text == "Выделить 1000₽ на полив газона.") == 1
    assert sum(1 for r in ev if r.text == "Решение: Выделить 1000₽ на полив газона.") == 1


# ---------------------------------------------------------------------------
# extractive fallback + validation + semantic checks
# ---------------------------------------------------------------------------


def test_extractive_digest_is_valid_and_keeps_finance_and_ambiguity_verbatim():
    ev = _ev_full()
    digest = extractive_digest(ev, title="Полив газона")
    assert validate_digest(digest, ev)
    assert semantic_check(digest, ev)
    assert digest["summary"].count(".") <= 2  # one sentence (dates/sums may contain dots)
    assert digest["summary"].startswith("Полив газона — выделить 1000₽")
    by_id = {c["record_id"]: c for c in digest["claims"]}
    assert by_id["d1"]["quote"] == "Возможно, перенести полив на вечер."
    assert by_id["d1"]["kind"] == "tentative"
    assert by_id["d2"]["quote"] == "Бюджет: 2000₽ на инструмент."
    assert by_id["d0"]["kind"] == "current_decision"


def test_extractive_digest_empty_evidence_is_neutral_and_valid():
    digest = extractive_digest([], title="Без записей")
    assert digest == {"summary": "Сведений для краткого изложения нет.", "claims": []}
    # adapter requires at least one claim; callers must treat this as "no data"
    assert not validate_digest(digest, [])
    assert not semantic_check(digest, [])


def test_extractive_digest_unknown_explicit_record_is_quoted_verbatim():
    ev = [
        SourceRecord(
            id="d0",
            text="Решение: Выделить 1000₽ на полив газона.",
            kind="explicit_record",
            provenance="unknown",
        )
    ]
    digest = extractive_digest(ev)
    assert validate_digest(digest, ev)
    assert semantic_check(digest, ev)
    top = next(c for c in digest["claims"] if c["record_id"] == "d0")
    assert top["quote"] == ev[0].text
    assert top["kind"] == "recorded_decision"


def test_semantic_check_rejects_partial_ambiguous_quote_and_finance_omission():
    ev = [
        SourceRecord(
            id="t",
            text="Возможно, перенести полив на вечер.",
            kind="tentative",
            provenance="current",
        ),
        SourceRecord(
            id="f",
            text="Бюджет: 2000₽ на инструмент.",
            kind="context",
            provenance="current",
        ),
    ]
    partial = {
        "summary": "Обсудили перенос.",
        "claims": [
            {"record_id": "t", "quote": "Возможно, перенести", "kind": "tentative"},
            {"record_id": "f", "quote": "Бюджет: 2000₽ на инструмент.", "kind": "context"},
        ],
    }
    assert validate_digest(partial, ev)
    assert not semantic_check(partial, ev)

    omitted = {
        "summary": "Обсудили перенос.",
        "claims": [
            {"record_id": "t", "quote": ev[0].text, "kind": "tentative"},
            {"record_id": "f", "quote": "Бюджет: 2000", "kind": "context"},
        ],
    }
    assert not semantic_check(omitted, ev)


def test_semantic_check_requires_decision_claim_for_decision_assertion():
    ev = [
        SourceRecord(id="c", text="Обсудили полив газона.", kind="context", provenance="current")
    ]
    output = {
        "summary": "Решили поливать газон по утрам.",
        "claims": [{"record_id": "c", "quote": ev[0].text, "kind": "context"}],
    }
    assert validate_digest(output, ev)
    assert not semantic_check(output, ev)
    negated_ev = [
        SourceRecord(
            id="c", text="Решение не принято; обсудили полив газона.", kind="context", provenance="current"
        )
    ]
    negated = {
        "summary": "Вопрос рассмотрен, решение не принято.",
        "claims": [{"record_id": "c", "quote": negated_ev[0].text, "kind": "context"}],
    }
    assert semantic_check(negated, negated_ev)


def test_validate_rejects_fabricated_number_and_citation():
    ev = _ev_current()
    bad_number = {
        "summary": "Выделили 9999₽ на полив.",
        "claims": [
            {"record_id": "d0", "quote": "Решение: Выделить 1000₽ на полив газона.", "kind": "current_decision"}
        ],
    }
    assert not validate_digest(bad_number, ev)
    assert not semantic_check(bad_number, ev)
    bad_quote = {
        "summary": "Полив согласован.",
        "claims": [{"record_id": "d0", "quote": "Выделить 5000₽", "kind": "current_decision"}],
    }
    assert not validate_digest(bad_quote, ev)


# ---------------------------------------------------------------------------
# content hash + private cache
# ---------------------------------------------------------------------------


def test_content_key_is_sha256_and_changes_with_content():
    key1 = digest_content_key(_ev_current(), title="Полив газона")
    key2 = digest_content_key(_ev_current(), title="Полив газона")
    assert key1 == key2
    assert len(key1) == 64 and all(c in "0123456789abcdef" for c in key1)
    payload = {
        "v": 1,
        "title": "Полив газона",
        "max_chars": 500,
        "records": [
            {"id": "title", "text": "Полив газона", "kind": "context", "provenance": "current"},
            {
                "id": "d0",
                "text": "Решение: Выделить 1000₽ на полив газона.",
                "kind": "explicit_record",
                "provenance": "current",
            },
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert key1 == hashlib.sha256(raw.encode("utf-8")).hexdigest()
    changed = _ev_current() + [
        SourceRecord(id="x", text="Уточнили дату.", kind="context", provenance="current")
    ]
    assert digest_content_key(changed, title="Полив газона") != key1


def test_cache_is_private_disk_json_and_reused_without_llm(tmp_path):
    cache_dir = tmp_path / "digest-cache"
    cache = DigestCache(cache_dir)
    ev = _ev_current()
    key = digest_content_key(ev, title="Полив газона")
    cache.put(key, {"digest": extractive_digest(ev, title="Полив газона"), "source": "llm"})
    assert cache_dir.exists()
    assert stat.S_IMODE(os.stat(cache_dir).st_mode) == 0o700
    path = cache_dir / f"{key}.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["key"] == key and payload["version"] == 1

    llm = FakeLLM(exc=RuntimeError("must not be called"))
    result = asyncio.run(
        build_digest(ev, title="Полив газона", llm=llm, cache=DigestCache(cache_dir))
    )
    assert isinstance(result, DigestResult)
    assert result.source == "cache"
    assert result.cache_key == key
    assert llm.calls == []
    assert semantic_check(result.digest, ev)


def test_bad_cache_entry_is_ignored_and_falls_back(tmp_path):
    cache = DigestCache(tmp_path / "cache")
    ev = _ev_current()
    key = digest_content_key(ev, title="Полив газона")
    cache.put(
        key,
        {"summary": "Выделили 9999₽ на полив.", "claims": []},
    )
    result = asyncio.run(build_digest(ev, title="Полив газона", llm=None, cache=cache))
    assert result.source == "extractive"
    assert validate_digest(result.digest, ev)
    assert "9999" not in result.digest["summary"]


def test_cache_key_rejects_non_hash_keys():
    cache = DigestCache(memory_only=True)
    cache.put("not-a-key", {"summary": "x"})
    assert cache.get("not-a-key") is None


# ---------------------------------------------------------------------------
# LLM path: no tools, strict schema, validation, failure fallbacks
# ---------------------------------------------------------------------------


def test_llm_valid_json_is_returned_and_cached(tmp_path):
    ev = _ev_current()
    response = json.dumps(
        {
            "summary": "Полив газона согласован: выделить 1000₽ на полив.",
            "claims": [
                {
                    "record_id": "d0",
                    "quote": "Решение: Выделить 1000₽ на полив газона.",
                    "kind": "current_decision",
                }
            ],
        },
        ensure_ascii=False,
    )
    llm = FakeLLM(response)
    cache = DigestCache(tmp_path / "cache")
    result = asyncio.run(
        build_digest(ev, title="Полив газона", llm=llm, cache=cache, timeout=1.0)
    )
    assert result.source == "llm"
    assert result.digest["summary"].startswith("Полив газона согласован")
    assert len(llm.calls) == 1
    system, user = llm.calls[0]
    assert "не вызывай инструменты" in system.lower()
    assert "Полив газона" in user
    assert "Выделить 1000₽" in user
    assert "tools" not in system.lower() or "не вызывай инструменты" in system.lower()
    # cache hit without calling the model again
    again = asyncio.run(
        build_digest(ev, title="Полив газона", llm=FakeLLM(exc=RuntimeError("boom")), cache=cache)
    )
    assert again.source == "cache"
    assert again.digest["summary"] == result.digest["summary"]


def test_llm_hallucinated_number_or_bad_quote_falls_back():
    ev = _ev_current()
    for bad in (
        {
            "summary": "Полив газона согласован на 9999₽.",
            "claims": [
                {"record_id": "d0", "quote": ev[1].text, "kind": "current_decision"}
            ],
        },
        {
            "summary": "Полив газона согласован.",
            "claims": [{"record_id": "d0", "quote": "Выделить 5000₽", "kind": "current_decision"}],
        },
        {"summary": "Полив газона согласован.", "claims": []},
    ):
        llm = FakeLLM(json.dumps(bad, ensure_ascii=False))
        result = asyncio.run(build_digest(ev, title="Полив газона", llm=llm, timeout=1.0))
        assert result.source == "extractive"
        assert result.diagnostic == "invalid_output"
        assert validate_digest(result.digest, ev)
        assert "9999" not in result.digest["summary"]


def test_llm_invalid_json_falls_back():
    ev = _ev_current()
    llm = FakeLLM("not json at all")
    result = asyncio.run(build_digest(ev, title="Полив газона", llm=llm, timeout=1.0))
    assert result.source == "extractive"
    assert result.diagnostic == "invalid_output"


def test_llm_timeout_falls_back_without_raising():
    ev = _ev_current()
    llm = FakeLLM(
        json.dumps(
            {
                "summary": "Полив согласован.",
                "claims": [{"record_id": "d0", "quote": ev[1].text, "kind": "current_decision"}],
            },
            ensure_ascii=False,
        ),
        hang=True,
    )
    result = asyncio.run(build_digest(ev, title="Полив газона", llm=llm, timeout=0.01))
    assert result.source == "extractive"
    assert result.diagnostic == "timeout"
    assert validate_digest(result.digest, ev)


def test_llm_429_and_generic_error_fall_back_deterministically():
    ev = _ev_current()
    for exc, tag in (
        (RuntimeError("HTTP 429 Too Many Requests"), "429"),
        (RuntimeError("connection reset"), "llm_error"),
    ):
        result = asyncio.run(
            build_digest(ev, title="Полив газона", llm=FakeLLM(exc=exc), timeout=1.0)
        )
        assert result.source == "extractive"
        assert result.diagnostic == tag
        assert result.digest == extractive_digest(ev, title="Полив газона")


def test_llm_interface_accepts_async_callable_and_response_fences():
    ev = _ev_current()
    payload = {
        "summary": "Полив согласован.",
        "claims": [{"record_id": "d0", "quote": ev[1].text, "kind": "current_decision"}],
    }

    async def llm(system: str, user: str, response_format: dict):
        assert response_format["type"] == "json_schema"
        assert "Полив газона" in user
        return "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"

    result = asyncio.run(build_digest(ev, title="Полив газона", llm=llm, timeout=1.0))
    assert result.source == "llm"
    assert validate_digest(result.digest, ev)


def test_llm_prompt_contains_only_title_and_records():
    ev = _ev_current()
    captured: dict[str, str] = {}

    class Recorder:
        async def complete_json(self, *, system: str, user: str) -> str:
            captured["system"] = system
            captured["user"] = user
            return json.dumps(
                {
                    "summary": "Полив согласован.",
                    "claims": [
                        {"record_id": "d0", "quote": ev[1].text, "kind": "current_decision"}
                    ],
                },
                ensure_ascii=False,
            )

    asyncio.run(build_digest(ev, title="Полив газона", llm=Recorder(), timeout=1.0))
    assert captured["user"].startswith("Карточка: Полив газона")
    assert "СЕКРЕТ_ВНЕ_ЗАПИСЕЙ" not in captured["user"] + captured["system"]
    assert "tools" not in captured["system"].lower().replace("не вызывай инструменты", "")
    assert "Выделить 1000₽" in captured["user"]
