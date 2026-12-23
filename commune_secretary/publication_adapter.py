"""Presentation helpers: use with existing publication_blocks/pack_units.
The caller provides the validated title_link node from production code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SourceRecord:
    id: str
    text: str
    kind: str  # context / explicit_record / action_candidate / tentative
    provenance: str  # current / historical / unknown


def _flat(s: str) -> str:
    return " ".join(s.split())


def validate_digest(output: dict, evidence: list[SourceRecord]) -> bool:
    """Structural guard, NOT a proof of semantic entailment.
    Validate exact quotes and numeric literals. Production must separately
    check semantic support and retain an extractive fallback.
    """
    if not isinstance(output, dict) or set(output) != {"summary", "claims"}:
        return False
    if not isinstance(output["summary"], str) or not 1 <= len(output["summary"].strip()) <= 500:
        return False
    if "\n" in output["summary"] or not isinstance(output["claims"], list) or not output["claims"]:
        return False
    by_id = {r.id: r for r in evidence}
    if len(by_id) != len(evidence):
        return False
    quotes = []
    for c in output["claims"]:
        if not isinstance(c, dict) or set(c) != {"record_id", "quote", "kind"}:
            return False
        if (
            not isinstance(c["record_id"], str)
            or not isinstance(c["quote"], str)
            or not c["quote"].strip()
        ):
            return False
        r = by_id.get(c["record_id"])
        if r is None or c["quote"] not in r.text:
            return False
        if c["kind"] not in ("context", "tentative", "recorded_decision", "current_decision"):
            return False
        if c["kind"] in ("recorded_decision", "current_decision") and r.kind not in (
            "explicit_record",
            "action_candidate",
        ):
            return False
        if c["kind"] == "current_decision" and r.provenance != "current":
            return False
        quotes.append(c["quote"])

    # Conservative guard: numbers in the proposed sentence must be in evidence.
    # It deliberately rejects transformations such as 15к -> 15000; fallback is fine.
    def nums(s: str) -> set[str]:
        return set(re.findall(r"\d+", s))

    return nums(output["summary"]) <= nums(" ".join(quotes))


def question_blocks(
    *,
    title_node,
    summary: str | None,
    decision: str | None = None,
    status: str | None = None,
    material_note: str | None = None,
    source_texts: list[str] | None = None,
) -> list[dict]:
    """One visible title, digest, optional distinct decision, concise status.
    Full evidence lives inside native details, never cut to an arbitrary limit.
    Caller's existing packer must split oversized blocks without loss.
    """

    def p(t):
        return {"type": "paragraph", "text": t}

    out = [p(title_node)]
    if summary and summary.strip():
        out.append(p(summary.strip()))
    if decision and decision.strip() and _flat(decision) != _flat(summary or ""):
        out.append(p([{"type": "bold", "text": "Решение: "}, decision.strip()]))
    if status:
        out.append(p({"type": "italic", "text": status.strip()}))
    if material_note:
        out.append(p(material_note.strip()))
    texts = [s for s in source_texts or [] if isinstance(s, str) and s.strip()]
    if texts:
        out.append({"type": "details", "summary": "Подробнее", "blocks": [p(s) for s in texts]})
    return out
