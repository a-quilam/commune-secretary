"""Deterministic ordering for human-assisted name recognition (not assignment)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

PAGE_SIZE = 4


def normalize_name(value: str) -> str:
    """Compatible with existing matcher semantics; normalize Unicode composition."""
    value = unicodedata.normalize("NFC", value or "").lower().replace("ё", "е")
    return " ".join(re.sub(r"[^\w\s]", " ", value).split())


def damerau_levenshtein(a: str, b: str) -> int:
    """Unrestricted Damerau–Levenshtein, unit insert/delete/substitute/transpose.

    Unlike optimal string alignment, a substring may be edited more than once.
    Implements the last-occurrence dynamic programming algorithm.
    """
    if a == b:
        return 0
    n, m = len(a), len(b)
    if not n or not m:
        return n + m
    sentinel = n + m
    d = [[0] * (m + 2) for _ in range(n + 2)]
    d[0][0] = sentinel
    for i in range(n + 1):
        d[i + 1][0], d[i + 1][1] = sentinel, i
    for j in range(m + 1):
        d[0][j + 1], d[1][j + 1] = sentinel, j
    last: dict[str, int] = {}
    for i in range(1, n + 1):
        last_match = 0
        for j in range(1, m + 1):
            i1 = last.get(b[j - 1], 0)
            j1 = last_match
            cost = int(a[i - 1] != b[j - 1])
            if cost == 0:
                last_match = j
            d[i + 1][j + 1] = min(
                d[i][j] + cost,
                d[i + 1][j] + 1,
                d[i][j + 1] + 1,
                d[i1][j1] + (i - i1 - 1) + 1 + (j - j1 - 1),
            )
        last[a[i - 1]] = i
    return d[n + 1][m + 1]


@dataclass(frozen=True)
class Candidate:
    tg_user_id: int
    label: str
    distance: int
    variant_count: int

    def to_record(self) -> dict[str, Any]:
        return {
            "tg_user_id": self.tg_user_id,
            "label": self.label,
            "distance": self.distance,
            "variant_count": self.variant_count,
        }


def rank_candidates(
    raw_name: str,
    members: Iterable[Any],
    *,
    norm: Callable[[str], str] = normalize_name,
) -> tuple[Candidate, ...]:
    """Rank ACTIVE real members; never infer or persist an identity.

    First four: minimum distance to display name or a confirmed name variant.
    Distance ties: fewer distinct additional variants, name, stable Telegram ID.
    Remainder: fewest additional variants, then distance, name, stable ID.
    No unconfirmed username, group author, or fuzzy mapping is used as evidence.
    The caller must pass the actual roster and persist the returned order for
    the request/recipient before delivering its first screen.
    """
    query = norm(raw_name)
    if not query:
        raise ValueError("empty recognition name")
    ranked: list[Candidate] = []
    seen: set[int] = set()
    for member in members:
        uid = getattr(member, "tg_user_id", None)
        if type(uid) is not int or uid <= 0:
            continue
        if getattr(member, "membership_state", None) != "active":
            continue
        label = " ".join((getattr(member, "display_name", "") or "").split())
        primary = norm(label)
        if not primary:
            continue
        if uid in seen:
            raise ValueError("duplicate member ID in roster")
        seen.add(uid)
        variants = getattr(member, "name_variants", ()) or ()
        if isinstance(variants, str):
            raise ValueError("name_variants must be a sequence, not serialized text")
        extra = {norm(v) for v in variants if isinstance(v, str)} - {"", primary}
        distance = min(damerau_levenshtein(query, n) for n in {primary, *extra})
        ranked.append(Candidate(uid, label, distance, len(extra)))

    def near(c: Candidate) -> tuple[int, int, str, int]:
        return (c.distance, c.variant_count, norm(c.label), c.tg_user_id)

    def few(c: Candidate) -> tuple[int, int, str, int]:
        return (c.variant_count, c.distance, norm(c.label), c.tg_user_id)

    ranked.sort(key=near)
    return tuple(ranked[:PAGE_SIZE] + sorted(ranked[PAGE_SIZE:], key=few))


def restore_snapshot(records: Sequence[dict[str, Any]]) -> tuple[Candidate, ...]:
    """Load persisted ranking in original order; reject malformed snapshots."""
    result: list[Candidate] = []
    seen: set[int] = set()
    for row in records:
        uid, label = row["tg_user_id"], row["label"]
        distance, count = row["distance"], row["variant_count"]
        if (
            type(uid) is not int or uid <= 0 or uid in seen
            or not isinstance(label, str) or not label.strip()
            or type(distance) is not int or distance < 0
            or type(count) is not int or count < 0
        ):
            raise ValueError("invalid candidate snapshot")
        seen.add(uid)
        result.append(Candidate(uid, label, distance, count))
    return tuple(result)


@dataclass(frozen=True)
class CandidatePage:
    index: int
    candidates: tuple[Candidate, ...]
    has_other: bool


def candidate_page(snapshot: Sequence[Candidate], index: int) -> CandidatePage:
    total = max(1, (len(snapshot) + PAGE_SIZE - 1) // PAGE_SIZE)
    if type(index) is not int or not 0 <= index < total:
        raise ValueError("invalid candidate page")
    start = index * PAGE_SIZE
    return CandidatePage(index, tuple(snapshot[start:start + PAGE_SIZE]), index + 1 < total)


def action_is_visible(page: CandidatePage, action: str, arg: str | None) -> bool:
    """Check against the persisted currently visible page, not the live ranking.

    This is in addition to actor/admission/request/message/version checks and
    rechecking the chosen member's current admission at mutation time.
    """
    if action == "pk":
        return any(arg == str(c.tg_user_id) for c in page.candidates)
    if action == "pg":
        return page.has_other and arg == str(page.index + 1)
    if action == "na":
        return not page.has_other and arg is None
    return False
