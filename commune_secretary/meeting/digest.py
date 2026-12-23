"""Hybrid extractive + validated LLM micro-summary for Horsec 0.2.5.

The module is deliberately split into pure deterministic helpers (evidence
building, extractive fallback, semantic check, content-hash key) and one
async entry point :func:`build_digest`, which is the only place that talks to
the existing LLM adapter.  Failure of the model (timeout, HTTP 429, invalid
JSON, failed validation) never raises: the deterministic extractive variant is
returned instead, so the 06:00 protocol delivery is not delayed or moved.

No I/O happens outside the optional private JSON cache; the LLM call receives
only the card title and the source records, without tools.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..protocol_core import changed_records, records
from ..publication_adapter import SourceRecord, validate_digest
from . import rendering as r
from .models import Decision, DecisionKind, Question
from .readable import html_to_readable

SCHEMA_VERSION = 1
MAX_SUMMARY_CHARS = 500
EMPTY_SUMMARY = "Сведений для краткого изложения нет."
GENERIC_CURRENT_SUMMARY = "Вопрос рассмотрен на собрании."
GENERIC_RECORDED_SUMMARY = "В карточке есть запись о решении."
FALLBACK_SUMMARY = "Сведения требуют уточнения."
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "horsec" / "digest-cache"

DIGEST_SYSTEM_PROMPT = (
    "Ты пишешь краткую сводку одного вопроса собрания. Используй ТОЛЬКО текст "
    "карточки и переданные записи; не вызывай инструменты, не используй внешние "
    "знания. Верни строго JSON вида {\"summary\": str, \"claims\": [...]}. "
    "summary — ровно одно предложение (до 500 символов, без переводов строк), "
    "которое передаёт смысл вопроса или итог обсуждения. Не добавляй чисел, "
    "которых нет в цитатах. claims — дословные цитаты из record.text: "
    "record_id из списка, quote ДОСЛОВНО (подстрока record.text), kind из "
    "context / tentative / recorded_decision / current_decision. "
    "current_decision допустим только для явной записи решения с provenance=current. "
    "Неоднозначные записи (kind=tentative или provenance=unknown) и финансовые "
    "факты цитируй ДОСЛОВНО целиком, включая сумму и валюту."
)

DIGEST_RESPONSE_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "MeetingQuestionDigest",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["summary", "claims"],
            "properties": {
                "summary": {"type": "string"},
                "claims": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["record_id", "quote", "kind"],
                        "properties": {
                            "record_id": {"type": "string"},
                            "quote": {"type": "string"},
                            "kind": {
                                "type": "string",
                                "enum": [
                                    "context",
                                    "tentative",
                                    "recorded_decision",
                                    "current_decision",
                                ],
                            },
                        },
                    },
                },
            },
        },
    },
}


@dataclass(frozen=True)
class DigestResult:
    """Result of a digest attempt plus honest provenance of the variant."""

    digest: dict[str, Any]
    source: str  # llm | cache | extractive
    cache_key: str
    diagnostic: str | None = None


# ---------------------------------------------------------------------------
# deterministic helpers
# ---------------------------------------------------------------------------

_LEAD_DATE = re.compile(r"^\s*\d{1,2}\.\d{1,2}(?:\.\d{4})?\s*[:\-—–]?\s*")
_DECISION_PREFIX = re.compile(
    r"^(?:решение(?:\s+собрания)?|решили|итог|согласованный\s+бюджет)\s*:\s*", re.I
)
_MONEY_TOKEN_RE = re.compile(
    r"\d[\d\s\u00a0]*(?:[.,]\d+)?\s*"
    r"(?:₽|руб\w*\.?|р\.|тыс\.?(?:\s*руб\w*)?|млн(?:\s*руб\w*)?|млрд(?:\s*руб\w*)?|"
    r"долл\w*|€|\$|%)",
    re.I,
)
_FINANCE_WORD_RE = re.compile(
    r"\b(?:бюджет\w*|оплат\w*|стоимост\w*|цен[аыуе]|итого|скидк\w*|расход\w*|"
    r"затрат\w*|выдели\w*|деньг\w*)\b",
    re.I,
)
_DECISION_ASSERT_RE = re.compile(
    r"\b(?:решено|решили|принято|утвержден\w*|согласован\w*|выделен\w*|"
    r"назначен\w*|запрещ\w*|разреш\w*)\b",
    re.I,
)
_NEGATED_DECISION_RE = re.compile(
    r"\bне\s+(?:решено|решили|принято|утвержден\w*|согласован\w*|выделен\w*|"
    r"назначен\w*|запрещ\w*|разреш\w*)\b",
    re.I,
)
_NEGATION_RE = re.compile(r"(?<!\w)не(?!\w)", re.I)
_FENCES_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
_KEY_RE = re.compile(r"^[0-9a-f]{64}$")


def _flat(text: str) -> str:
    return " ".join(str(text or "").split())


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+", str(text or "")))


def _sentences(text: str) -> list[str]:
    flat = _flat(text)
    if not flat:
        return []
    return [p.strip() for p in re.split(r"(?<=[.!?…])\s+", flat) if p.strip()]


def _strip_decision_prefix(text: str) -> str:
    s = _LEAD_DATE.sub("", _flat(text), count=1)
    s = _DECISION_PREFIX.sub("", s, count=1)
    return s.strip()


def _cap(text: str, max_chars: int) -> str:
    s = _flat(text)
    if len(s) <= max_chars:
        return s
    cut = s[: max(1, max_chars - 1)]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:—-") + "…"


def _one_sentence(text: str, max_chars: int = MAX_SUMMARY_CHARS) -> str:
    sents = _sentences(_strip_decision_prefix(text))
    s = sents[0] if sents else _flat(text)
    s = _cap(s, max_chars)
    if s and s[-1] not in ".!?…":
        s += "."
    return s


def _lower_first(text: str) -> str:
    if text and text[0].isupper() and not text[:2].isupper():
        return text[0].lower() + text[1:]
    return text


def _is_finance(text: str) -> bool:
    if _MONEY_TOKEN_RE.search(text or ""):
        return True
    return bool(_FINANCE_WORD_RE.search(text or "") and re.search(r"\d", text or ""))


def _finance_sentences(text: str) -> list[str]:
    out = []
    for sent in _sentences(text):
        core = _strip_decision_prefix(sent)
        if _is_finance(core):
            out.append(core)
    return out


def _is_ambiguous(record: SourceRecord) -> bool:
    """Unconfirmed decisions/tentative records must survive verbatim."""
    if record.kind == "tentative":
        return True
    return record.provenance == "unknown" and record.kind in {
        "explicit_record",
        "action_candidate",
    }


def _claim_kind(record: SourceRecord) -> str:
    if record.kind in {"explicit_record", "action_candidate"}:
        return "current_decision" if record.provenance == "current" else "recorded_decision"
    if record.kind == "tentative":
        return "tentative"
    return "context"


def _rank(record: SourceRecord) -> int:
    kind = _claim_kind(record)
    return {
        "current_decision": 0,
        "recorded_decision": 1,
        "tentative": 2,
        "context": 3,
    }.get(kind, 4)


def semantic_check(output: dict[str, Any], evidence: list[SourceRecord]) -> bool:
    """Deterministic semantic guard on top of structural ``validate_digest``.

    Checks what structure cannot: ambiguous decisions are quoted verbatim and
    not promoted to confirmed current decisions; sentences containing financial
    facts are quoted verbatim; a summary that asserts a decision has a decision
    claim behind it.
    """
    if not validate_digest(output, evidence):
        return False
    by_record: dict[str, list[dict[str, Any]]] = {}
    for claim in output["claims"]:
        by_record.setdefault(claim["record_id"], []).append(claim)

    for record in evidence:
        claims = by_record.get(record.id, [])
        if _is_ambiguous(record):
            ok = any(
                _flat(c["quote"]) == _flat(record.text)
                and c["kind"] in {"recorded_decision", "tentative", "context"}
                for c in claims
            )
            if not ok:
                return False
        if _is_finance(record.text):
            for sentence in _finance_sentences(record.text):
                if not any(_flat(sentence) in _flat(c["quote"]) for c in claims):
                    return False

    summary = _flat(output["summary"])
    positive = _NEGATED_DECISION_RE.sub(" ", summary)
    if _DECISION_ASSERT_RE.search(positive):
        kinds = {c["kind"] for c in output["claims"]}
        if not kinds & {"current_decision", "recorded_decision"}:
            return False
    summary_outside = summary
    quoted_negated = False
    for claim in output["claims"]:
        quote = _flat(claim["quote"])
        if not quote:
            continue
        variants = [quote]
        core = quote.strip(" .,:;!?…")
        if core and core != quote:
            variants.append(core)
        for variant in variants:
            pattern = re.compile(re.escape(variant), re.I)
            if not pattern.search(summary_outside):
                continue
            if _NEGATION_RE.search(variant):
                quoted_negated = True
            summary_outside = pattern.sub(" ", summary_outside)
            break
    summary_negated = bool(_NEGATION_RE.search(summary_outside)) or quoted_negated
    evidence_negated = any(_NEGATION_RE.search(record.text) for record in evidence)
    return summary_negated == evidence_negated


def extractive_digest(
    evidence: Sequence[SourceRecord],
    *,
    title: str | None = None,
    max_chars: int = MAX_SUMMARY_CHARS,
) -> dict[str, Any]:
    """Deterministic extractive variant that validates for non-empty evidence.

    Returns the ``{"summary", "claims"}`` shape for
    :func:`publication_adapter.validate_digest`.  Empty evidence yields a
    neutral summary with empty claims (the adapter rejects claim-less output;
    callers must treat it as "no data", never as a decision).
    """
    ev = list(evidence)
    if not ev:
        return {"summary": EMPTY_SUMMARY, "claims": []}
    limit = max(1, min(int(max_chars), MAX_SUMMARY_CHARS))
    ordered = sorted(ev, key=_rank)
    claims: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(record: SourceRecord, kind: str | None = None) -> None:
        if record.id in seen:
            return
        claims.append(
            {
                "record_id": record.id,
                "quote": record.text,
                "kind": kind or _claim_kind(record),
            }
        )
        seen.add(record.id)

    for record in ev:
        if _is_ambiguous(record):
            kind = "tentative" if record.kind == "tentative" else "recorded_decision"
            add(record, kind)
        elif _is_finance(record.text):
            add(record)

    primary = next((x for x in ordered if _claim_kind(x) == "current_decision"), None)
    if primary is None:
        primary = next((x for x in ordered if _claim_kind(x) == "recorded_decision"), None)
    if primary is not None:
        add(primary)
    decision_sentence = (
        _one_sentence(_strip_decision_prefix(primary.text), limit) if primary else ""
    )

    def quoted_text() -> str:
        return " ".join(c["quote"] for c in claims)

    def fits(text: str) -> bool:
        return (
            bool(text)
            and len(text) <= limit
            and "\n" not in text
            and _numbers(text) <= _numbers(quoted_text())
        )

    summary = ""
    title_clean = _one_sentence(title, limit) if title else ""
    title_record = next((x for x in ev if x.id == "title"), None)
    if title_clean:
        if title_record is not None:
            add(title_record, "context")
        if decision_sentence and _flat(title_clean) != _flat(decision_sentence):
            combined = _cap(
                f"{title_clean.rstrip('.!?…')} — {_lower_first(decision_sentence)}", limit
            )
            if fits(combined):
                summary = combined
        if not summary and fits(title_clean):
            summary = title_clean

    if not summary and primary is not None:
        context = next(
            (
                x
                for x in ordered
                if _claim_kind(x) == "context"
                and x.id != "title"
                and not _is_finance(x.text)
                and not _is_ambiguous(x)
            ),
            None,
        )
        if context is not None:
            add(context, "context")
            candidate = _one_sentence(_strip_decision_prefix(context.text), limit)
            if fits(candidate) and _flat(candidate) != _flat(decision_sentence):
                summary = candidate
        if not summary:
            generic = (
                GENERIC_CURRENT_SUMMARY
                if _claim_kind(primary) == "current_decision"
                else GENERIC_RECORDED_SUMMARY
            )
            if fits(generic):
                summary = generic

    if not summary:
        source = next(
            (
                x
                for x in ordered
                if _claim_kind(x) == "context" and not _is_finance(x.text)
            ),
            ordered[0],
        )
        add(source)
        candidate = _one_sentence(_strip_decision_prefix(source.text), limit)
        summary = candidate if fits(candidate) else _one_sentence(quoted_text(), limit)

    if not summary or not _numbers(summary) <= _numbers(quoted_text()):
        add(ordered[0])
        summary = FALLBACK_SUMMARY
    if primary is not None and _flat(summary) == _flat(decision_sentence):
        # Keep the meaning sentence distinct so the separate «Решение:» stays visible.
        generic = (
            GENERIC_CURRENT_SUMMARY
            if _claim_kind(primary) == "current_decision"
            else GENERIC_RECORDED_SUMMARY
        )
        if fits(generic):
            summary = generic
    if not claims:
        add(ordered[0])

    digest = {"summary": _cap(summary, limit), "claims": claims}
    if not validate_digest(digest, ev):
        digest = {"summary": FALLBACK_SUMMARY, "claims": claims}
    return digest


def digest_content_key(
    evidence: Sequence[SourceRecord],
    *,
    title: str | None = None,
    max_chars: int = MAX_SUMMARY_CHARS,
) -> str:
    """SHA-256 of the canonical content that fully determines the digest."""
    payload = {
        "v": SCHEMA_VERSION,
        "title": _flat(title or ""),
        "max_chars": int(max_chars),
        "records": [
            {
                "id": x.id,
                "text": x.text,
                "kind": x.kind,
                "provenance": x.provenance,
            }
            for x in evidence
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# evidence building from protocol_core
# ---------------------------------------------------------------------------


def evidence_from_records(
    items: Sequence[Any],
    *,
    provenance: str = "unknown",
    id_prefix: str = "r",
) -> list[SourceRecord]:
    """Wrap ``protocol_core.Record`` sequence into validated evidence."""
    return [
        SourceRecord(
            id=f"{id_prefix}{i}",
            text=item.text,
            kind=item.kind,
            provenance=provenance,
        )
        for i, item in enumerate(items)
    ]


def evidence_from_text(raw: str | None, *, provenance: str = "unknown") -> list[SourceRecord]:
    """All readable blocks of one text (``protocol_core.records``)."""
    return evidence_from_records(records(raw), provenance=provenance)


def evidence_from_change(
    before: str | None,
    after: str | None,
    *,
    before_known: bool,
    provenance: str = "current",
) -> list[SourceRecord]:
    """Only changed/new blocks (``protocol_core.changed_records``).

    If ``before_known`` is False the core contract forbids treating missing
    before as empty, so the result is empty; callers may combine it with
    :func:`evidence_from_text`.
    """
    changed = changed_records(before, after, before_known=before_known)
    return evidence_from_records(changed, provenance=provenance)


def evidence_from_card(
    description: str | None,
    *,
    before: str | None = None,
    before_known: bool = False,
    description_provenance: str = "unknown",
    id_prefix: str = "d",
) -> list[SourceRecord]:
    """Hybrid evidence for a card text: full blocks + changed blocks marked current.

    Unchanged blocks keep ``description_provenance`` (caller decides whether
    the description is current or historical for this question); blocks added
    or edited since the known ``before`` snapshot become ``current``.
    """
    full = records(description)
    changed = changed_records(before, description, before_known=before_known) if before_known else []
    pending = Counter(_flat(x.text) for x in changed)
    out: list[SourceRecord] = []
    for i, item in enumerate(full):
        key = _flat(item.text)
        if pending[key] > 0:
            pending[key] -= 1
            prov = "current"
        else:
            prov = description_provenance
        out.append(
            SourceRecord(id=f"{id_prefix}{i}", text=item.text, kind=item.kind, provenance=prov)
        )
    tail = 0
    for key, count in pending.items():
        if count <= 0:
            continue
        # Defensive: changed_records is a subset of records(after) in normal flow.
        original = next((x for x in changed if _flat(x.text) == key), None)
        if original is None:
            continue
        out.append(
            SourceRecord(
                id=f"{id_prefix}c{tail}",
                text=original.text,
                kind=original.kind,
                provenance="current",
            )
        )
        tail += 1
    return out


def _decision_provenance(decision: Decision, question: Question) -> str:
    kind = decision.kind or question.decision_kind
    if decision.belongs_to == "historical" or kind == DecisionKind.HISTORICAL:
        return "historical"
    if decision.belongs_to == "current" and kind == DecisionKind.CONFIRMED_CURRENT:
        return "current"
    return "unknown"


def _decision_record_kind(decision: Decision, question: Question) -> str:
    kind = decision.kind or question.decision_kind
    text = _flat(html_to_readable(decision.text))
    blocks = records(text)
    hedged = any(x.kind == "tentative" for x in blocks)
    if kind == DecisionKind.CONFLICTING or hedged:
        return "tentative"
    return "explicit_record"


def evidence_from_question(
    question: Question,
    *,
    before: str | None = None,
    before_known: bool = False,
    description_provenance: str = "unknown",
    include_title: bool = True,
) -> list[SourceRecord]:
    """Evidence for one protocol question: title, card description, decisions.

    Decision provenance follows the extracted decision class: confirmed current
    -> ``current``; historical -> ``historical``; candidate / date-unknown /
    unconfirmed -> ``unknown`` (never promoted to a current decision).
    Duplicate texts are collapsed, preferring the strongest provenance.
    """
    candidates: list[tuple[str, SourceRecord, int]] = []
    if include_title:
        title = r._public_label(r._card_label(question.card))
        if title and title != r.UNAVAILABLE_CARD_LABEL:
            candidates.append(
                (
                    _flat(title),
                    SourceRecord(id="title", text=title, kind="context", provenance="current"),
                    1,
                )
            )
    for record in evidence_from_card(
        question.card.description,
        before=before,
        before_known=before_known,
        description_provenance=description_provenance,
    ):
        candidates.append((_flat(record.text), record, 0))
    for i, decision in enumerate(question.decisions):
        text = _flat(html_to_readable(decision.text))
        if not text:
            continue
        provenance = _decision_provenance(decision, question)
        kind = _decision_record_kind(decision, question)
        record = SourceRecord(id=f"dec{i}", text=text, kind=kind, provenance=provenance)
        candidates.append((text, record, 1))

    prov_rank = {"current": 3, "historical": 2, "unknown": 1}
    chosen: dict[str, tuple[int, SourceRecord, int]] = {}
    order: list[str] = []
    for key, record, is_decision in candidates:
        score = prov_rank.get(record.provenance, 0) * 10 + is_decision
        if key not in chosen:
            order.append(key)
            chosen[key] = (score, record, len(order) - 1)
        elif score > chosen[key][0]:
            _, old, idx = chosen[key]
            chosen[key] = (score, record, idx)
    return [chosen[key][1] for key in order]


# ---------------------------------------------------------------------------
# private disk cache (JSON, never in Git)
# ---------------------------------------------------------------------------


class DigestCache:
    """Small JSON cache in a private directory, keyed by SHA-256 content hash.

    Directory defaults to ``$SECRETARY_DIGEST_CACHE_DIR`` or
    ``~/.cache/horsec/digest-cache`` with mode 0700; files are 0600.  Cache
    failures are swallowed: the protocol must never fail because of the cache.
    """

    def __init__(
        self,
        directory: Path | str | None = None,
        *,
        memory_only: bool = False,
    ) -> None:
        if directory is None:
            directory = os.environ.get("SECRETARY_DIGEST_CACHE_DIR") or DEFAULT_CACHE_DIR
        self.directory = Path(directory)
        self.memory_only = memory_only
        self._memory: dict[str, dict[str, Any]] = {}

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def get(self, key: str) -> dict[str, Any] | None:
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
            return None
        cached = self._memory.get(key)
        if cached is not None:
            return json.loads(json.dumps(cached))
        if self.memory_only:
            return None
        path = self._path(key)
        try:
            raw = path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(payload, dict) or payload.get("key") != key:
            return None
        entry = payload.get("entry")
        if not isinstance(entry, dict):
            return None
        self._memory[key] = entry
        return json.loads(json.dumps(entry))

    def put(self, key: str, entry: Mapping[str, Any]) -> None:
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
            return
        value = json.loads(json.dumps(dict(entry)))
        self._memory[key] = value
        if self.memory_only:
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with contextlib.suppress(OSError):
                os.chmod(self.directory, 0o700)
            payload = {"version": SCHEMA_VERSION, "key": key, "entry": value}
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{key[:12]}.", suffix=".tmp", dir=str(self.directory)
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp_name, 0o600)
                os.replace(tmp_name, self._path(key))
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
        except OSError:
            # Cache is an optimisation; never break the protocol because of it.
            return


# ---------------------------------------------------------------------------
# LLM adapter bridge (внешний LLM-адаптер проекта, no tools)
# ---------------------------------------------------------------------------


class DigestLLMAdapter:
    """Мост к LLM-адаптеру проекта (complete_json), no tools.

    Uses the low-level ``_chat(system, user, response_format=...)`` call, which
    sends only messages (no tools) and enforces the strict JSON schema.
    """

    def __init__(self, llm: Any) -> None:
        self._llm = llm

    async def complete_json(self, *, system: str, user: str) -> str:
        return await self._llm._chat(
            system, user, response_format=DIGEST_RESPONSE_FORMAT
        )


async def _call_llm(llm: Any, *, system: str, user: str) -> str:
    if hasattr(llm, "complete_json"):
        result = llm.complete_json(system=system, user=user)
    elif hasattr(llm, "_chat"):
        result = llm._chat(system, user, response_format=DIGEST_RESPONSE_FORMAT)
    elif callable(llm):
        result = llm(system, user, DIGEST_RESPONSE_FORMAT)
    else:
        raise TypeError("llm must provide complete_json, _chat or be callable")
    if inspect.isawaitable(result):
        result = await result
    return result if isinstance(result, str) else str(result)


def digest_prompt(
    evidence: Sequence[SourceRecord],
    *,
    title: str | None = None,
) -> str:
    """Prompt containing only the card title and the source records."""
    lines = [f"Карточка: {_flat(title or '') or '—'}", "", "Записи (единственный источник фактов):"]
    for record in evidence:
        lines.append(
            f"[{record.id}] kind={record.kind} provenance={record.provenance}"
        )
        lines.append(record.text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _parse_llm_output(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    text = _FENCES_RE.sub("", text).strip()
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _error_tag(exc: BaseException) -> str:
    message = str(exc)
    if "429" in message or getattr(exc, "status_code", None) == 429:
        return "429"
    return "llm_error"


async def build_digest(
    evidence: Sequence[SourceRecord],
    *,
    title: str | None = None,
    llm: Any | None = None,
    cache: DigestCache | None = None,
    timeout: float = 20.0,
    max_chars: int = MAX_SUMMARY_CHARS,
) -> DigestResult:
    """Build one validated question digest; never raises on model failure.

    Order: private cache by content SHA-256 -> LLM (structural validation by
    ``validate_digest`` + :func:`semantic_check`) -> deterministic extractive
    fallback.  Timeout/429/any model or validation error returns the fallback
    with a diagnostic tag, keeping the 06:00 delivery on schedule.
    """
    items = list(evidence)
    key = digest_content_key(items, title=title, max_chars=max_chars)
    fallback = extractive_digest(items, title=title, max_chars=max_chars)
    if cache is not None:
        cached = cache.get(key)
        if cached is not None:
            candidate = cached.get("digest")
            if isinstance(candidate, dict) and semantic_check(candidate, items):
                return DigestResult(
                    digest=candidate,
                    source="cache",
                    cache_key=key,
                    diagnostic=None,
                )
    if not items:
        return DigestResult(
            digest=fallback,
            source="extractive",
            cache_key=key,
            diagnostic="empty_evidence",
        )
    if llm is None:
        return DigestResult(digest=fallback, source="extractive", cache_key=key)

    try:
        raw = await asyncio.wait_for(
            _call_llm(
                llm,
                system=DIGEST_SYSTEM_PROMPT,
                user=digest_prompt(items, title=title),
            ),
            timeout=timeout,
        )
    except asyncio.CancelledError:
        raise
    except TimeoutError:
        return DigestResult(
            digest=fallback, source="extractive", cache_key=key, diagnostic="timeout"
        )
    except Exception as exc:  # noqa: BLE001 - fallback is the contract
        return DigestResult(
            digest=fallback,
            source="extractive",
            cache_key=key,
            diagnostic=_error_tag(exc),
        )

    parsed = _parse_llm_output(raw)
    if parsed is None or not semantic_check(parsed, items):
        return DigestResult(
            digest=fallback,
            source="extractive",
            cache_key=key,
            diagnostic="invalid_output",
        )
    if cache is not None:
        cache.put(key, {"digest": parsed, "source": "llm"})
    return DigestResult(digest=parsed, source="llm", cache_key=key)
