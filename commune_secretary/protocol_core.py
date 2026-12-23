"""Pure helpers for Horsec 0.2.5. No I/O, no LLM, no production mutations."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import time
from html.parser import HTMLParser
from uuid import UUID


@dataclass(frozen=True)
class ClockValue:
    value: time | None
    note: str
    raw: str
    issue: str | None = None


_CLOCK = re.compile(r"^\s*(\d{1,2})[:.](\d{2})(?!\d)(?=$|\s|[,;—–()])")
_MORE_CLOCK = re.compile(r"(?<!\d)\d{1,2}[:.]\d{2}(?!\d)")


def annotated_clock(raw: str | None) -> ClockValue:
    """Accept a leading clock and a human annotation; never guess between clocks."""
    s = (raw or "").strip()
    if not s:
        return ClockValue(None, "", s, "missing")
    m = _CLOCK.match(s)
    if not m:
        return ClockValue(None, "", s, "unrecognized")
    tail = s[m.end() :].strip(" ,;—–")
    try:
        t = time(int(m[1]), int(m[2]))
    except ValueError:
        return ClockValue(None, tail, s, "invalid")
    if _MORE_CLOCK.search(tail):
        return ClockValue(None, tail, s, "ambiguous")
    return ClockValue(t, tail, s)


class _Blocks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.blocks = {
            "p",
            "div",
            "section",
            "article",
            "li",
            "br",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "blockquote",
            "pre",
        }

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.skip += 1
        elif not self.skip:
            if tag in self.blocks:
                self.parts.append("\n")
            elif tag in {"td", "th"}:
                self.parts.append(" | ")

    def handle_startendtag(self, tag, attrs):
        if tag not in {"script", "style"}:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.skip = max(0, self.skip - 1)
        elif not self.skip and tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


_HTML = re.compile(
    r"</?(?:p|div|br|strong|b|em|i|span|table|tr|td|th|ul|ol|li|blockquote|script|style|h[1-6])\b[^>]*>",
    re.I,
)


def readable_blocks(raw: str | None) -> tuple[str, ...]:
    """Analysis projection only: retain raw HTML in the source snapshot."""
    s = raw or ""
    if _HTML.search(s):
        p = _Blocks()
        p.feed(s)
        p.close()
        s = "".join(p.parts)
    return tuple(line.strip() for line in s.splitlines() if line.strip())


_EXPLICIT = re.compile(r"^(?:решение(?:\s+собрания)?|решили|итог|согласованный бюджет)\s*:", re.I)
_ACTION = re.compile(
    r"^(?:приняли\b|согласовали\b|возмещаем\b|не запостим\b|не публикуем\b|запрещаем\b|вешаем\b|выделяем\b|делаем\b|пробуем\b)",
    re.I,
)
_HEDGE = re.compile(
    r"\b(?:вроде бы|предварительно|предлагается|предлагаю|предложение|возможно|не принято|не приняты|не окончательн\w*|тезисы обсуждения)\b",
    re.I,
)
_DATE = re.compile(r"^\s*\d{1,2}\.\d{1,2}(?:\.\d{4})?(?:\s|:|$)")


@dataclass(frozen=True)
class Record:
    index: int
    text: str
    kind: str  # explicit_record, action_candidate, tentative, context
    dated: bool


def records(raw: str | None) -> list[Record]:
    """Extract evidence, NOT proof of a current-meeting decision.

    No nonempty paragraph is dropped. Date and decision semantics are separate.
    Caller uses snapshots and event evidence to establish provenance.
    """
    out = []
    for i, block in enumerate(readable_blocks(raw)):
        v = re.sub(r"[*_]+", "", block).strip(" -•")
        dated = bool(_DATE.match(v))
        body = _DATE.sub("", v, count=1).strip(" :—–-") if dated else v
        if _HEDGE.search(body):
            kind = "tentative"
        elif _EXPLICIT.match(body):
            kind = "explicit_record"
        elif _ACTION.match(body):
            kind = "action_candidate"
        else:
            kind = "context"
        out.append(Record(i, block, kind, dated))
    return out


def changed_records(before: str | None, after: str | None, *, before_known: bool) -> list[Record]:
    """Multiset diff of blocks, no assumption that missing before means empty."""
    from collections import Counter

    if not before_known:
        return []
    counts = Counter(unicodedata.normalize("NFC", s) for s in readable_blocks(before))
    out = []
    for r in records(after):
        key = unicodedata.normalize("NFC", r.text)
        if counts[key]:
            counts[key] -= 1
        else:
            out.append(r)
    return out


def evidence_view(raw: str | None) -> dict:
    """Lossless fallback for rendering when semantic compression is unavailable."""
    rs = records(raw)
    return {
        "records": [r.__dict__ for r in rs],
        "candidates": [
            r.index for r in rs if r.kind in {"explicit_record", "action_candidate", "tentative"}
        ],
        "empty": not rs,
    }


def canonical_task_uuid(event: dict) -> str | None:
    """Real MCP message event IDs identify messages, not cards. Require taskId."""
    pid = event.get("taskId")
    if not isinstance(pid, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*-\d+", pid):
        return None
    content = event.get("content") or {}
    inner = content.get("rawEvent") or {} if isinstance(content, dict) else {}
    if not isinstance(inner, dict):
        return None
    if event.get("changeType") == "message":
        candidates = [event.get("objectId"), inner.get("obj")]
    else:
        candidates = [event.get("changedObjectId"), event.get("objectId"), inner.get("obj")]
    valid = set()
    for v in candidates:
        try:
            valid.add(str(UUID(str(v))))
        except (ValueError, TypeError, AttributeError):
            continue
    return next(iter(valid)) if len(valid) == 1 else None


EVENT_ALIASES = {
    "message": "task_comment_added",
    "restore": "task_restored",
    "complete": "task_archived",
    "uncomplete": "task_restored",
}


def infer_start_column(
    moves: list[dict], *, before_snapshot: str | None = None
) -> tuple[str | None, str]:
    """Input is already validated, chronologically ordered moves inside meeting.
    Do not use rename, done, executor or a sticker as a column transition.
    """
    if not moves:
        return before_snapshot, "snapshot" if before_snapshot else "unknown"
    first = moves[0].get("from")
    if not first:
        return before_snapshot, "snapshot" if before_snapshot else "unknown"
    if before_snapshot and before_snapshot != first:
        return None, "conflict"
    current = first
    for move in moves:
        if move.get("from") != current or not move.get("to"):
            return None, "conflict"
        current = move["to"]
    return first, "first_move"


def origin_from_column(
    column: str | None, *, prior_transfer: bool = False, created_during: bool = False
) -> str:
    """Only use proven column and transfer history; ignore initial author/assignee setup."""
    if prior_transfer or column == "Перенос":
        return "carried"
    if column in {"В работе", "Ждут", "Свободные задачи", "Готово", "Обсуждено"}:
        return "old"
    if column == "Новые вопросы" or created_during:
        return "new"
    return "unknown"
