"""Pure recipient resolution policy. Does not grant membership or send messages."""
from __future__ import annotations

import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass


def normal(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().replace("ё", "е").split())


@dataclass(frozen=True)
class Member:
    tg_id: int
    aliases: tuple[str, ...]
    admitted: bool
    can_dm: bool


@dataclass(frozen=True)
class Resolution:
    confirmed: tuple[int, ...]
    eligible: tuple[int, ...]
    unresolved_names: tuple[str, ...]
    unmapped_native: tuple[str, ...]
    code: str


def resolve(sticker: str | None, native_ids: Iterable[str], members: Iterable[Member],
            native_map: Mapping[str, int]) -> Resolution:
    """Resolve explicit responsible sticker plus native assignees.

    The sticker contains explicit co-responsibles (split only '+'). Native
    assignments are supplementary, not a requirement for each sticker name.
    A verified native subset is compatible; an unknown native ID is uncertainty,
    not a conflict. An actual contradiction with a fully resolved sticker
    blocks only that task pending evidence, never other tasks in the plan.
    A native ID outside a partially resolved sticker is not sent to, because
    it may correspond to an unresolved name; independently resolved names stay.
    Without a sticker, use independently mapped native IDs. Authorization and
    DM availability are independent, strict booleans. No fuzzy guessing.
    """
    by_id = {}
    by_alias: dict[str, set[int]] = defaultdict(set)
    for member in members:
        if type(member.tg_id) is not int or member.tg_id <= 0:
            raise ValueError("Invalid Telegram identifier")
        if member.tg_id in by_id and by_id[member.tg_id] != member:
            raise ValueError("Conflicting roster records")
        by_id[member.tg_id] = member
        for name in member.aliases:
            if normal(name):
                by_alias[normal(name)].add(member.tg_id)
    # A nonempty, malformed sticker is not silently treated as no assignment.
    has_sticker = bool(sticker and sticker.strip())
    labels = tuple(dict.fromkeys(normal(s) for s in (sticker or "").split("+") if normal(s)))
    names = set()
    unresolved = []
    for label in labels:
        ids = by_alias.get(label, set())
        if len(ids) == 1:
            names.update(ids)
        else:
            unresolved.append(label)
    if has_sticker and not labels:
        unresolved.append("invalid_sticker")
    native = set()
    unknown = []
    for uid in dict.fromkeys(native_ids):
        tid = native_map.get(uid)
        if type(tid) is int and tid in by_id:
            native.add(tid)
        else:
            unknown.append(uid)
    if has_sticker and names and not unresolved and native - names:
        return Resolution((), (), tuple(unresolved), tuple(unknown), "CONFLICTING_ASSIGNMENT")
    confirmed = names if has_sticker else native
    eligible = {tid for tid in confirmed if by_id[tid].admitted is True and by_id[tid].can_dm is True}
    if not has_sticker and not native and not unknown:
        code = "UNASSIGNED"
    elif not confirmed:
        code = "UNRESOLVED"
    elif unresolved or unknown or (has_sticker and native - names):
        code = "PARTIAL_IDENTITY"
    else:
        code = "IDENTITY_RESOLVED"
    return Resolution(tuple(sorted(confirmed)), tuple(sorted(eligible)), tuple(unresolved), tuple(unknown), code)
