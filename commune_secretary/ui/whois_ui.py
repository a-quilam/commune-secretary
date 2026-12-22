"""Compact WhoIs screen components for integration with the existing controller.

No network/DB calls. The `na` callback requires the new 0.2.2 handler described
in HERMES_PROMPT.md; do not activate the screen using the legacy parser alone.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .whois_order import Candidate, candidate_page

Encoder = Callable[[int, str, str | None], str]


@dataclass(frozen=True)
class Button:
    text: str
    data: str


@dataclass(frozen=True)
class View:
    text: str
    rows: tuple[tuple[Button, ...], ...]


def _encode(request_id: int, action: str, arg: str | None = None) -> str:
    """Same wire shape as domain.encode_request; prefer injecting that codec."""
    if type(request_id) is not int or request_id <= 0:
        raise ValueError("invalid request id")
    value = f"r{request_id}:{action}" + (f":{arg}" if arg is not None else "")
    if len(value.encode("utf-8")) > 64:
        raise ValueError("callback exceeds Telegram limit")
    return value


def render_whois(
    request_id: int,
    raw_name: str,
    snapshot: Sequence[Candidate],
    index: int = 0,
    *,
    encode: Encoder = _encode,
) -> View:
    page = candidate_page(snapshot, index)
    buttons = [Button(c.label, encode(request_id, "pk", str(c.tg_user_id))) for c in page.candidates]
    rows = [tuple(buttons[i:i + 2]) for i in range(0, len(buttons), 2)]
    if page.has_other:
        rows.append((Button("Другой", encode(request_id, "pg", str(index + 1))),))
    else:
        rows.append((Button("Не знаю / никого из списка", encode(request_id, "na", None)),))
    # Plain text: do not use HTML/Markdown without escaping raw_name.
    return View(f"Кто такой «{raw_name}»?", tuple(rows))


def render_optional_username(request_id: int, *, encode: Encoder = _encode) -> View:
    """Optional final step preserving old username mechanism, not a global lock."""
    return View(
        "Если знаешь его @username, пришли его. Иначе нажми «Не знаю».",
        ((Button("Не знаю", encode(request_id, "nk", None)),),),
    )


def to_domain_screen(view: View, *, request_id: int | None = None):
    """Adapter for the actual domain.Btn/Screen types at 990462b.

    The optional request_id sets the existing username input marker. New
    controller must persist this context per recipient and not block other users.
    """
    from ..domain import Btn, Screen

    rows = tuple(tuple(Btn(b.text, b.data) for b in row) for row in view.rows)
    if request_id is not None:
        return Screen(view.text, rows, edit_mode="wusr", edit_qid=request_id)
    return Screen(view.text, rows)
