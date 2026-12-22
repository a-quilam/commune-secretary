"""Deterministic Rich Message packing, splitting and limit validation (0.2.4).

The Bot API limits a rich message to 32768 characters, 500 blocks including
nested blocks, list items and table rows, 16 nesting levels and 20 columns per
table.  Normal publications stay a single message.  Oversized publications are
packed by semantic units (summary cards, protocol questions or details) and
only a unit that alone exceeds the limit is divided internally, without
dropping text or links.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from typing import Any

from .publication_blocks import inline_text, visible_text

MAX_CHARS = 32768
MAX_BLOCKS = 500
MAX_DEPTH = 16
MAX_COLS = 20
PLACEHOLDER = "000000 из 000000"

_ALLOWED_BLOCK_TYPES = {
    "paragraph",
    "heading",
    "blockquote",
    "details",
    "list",
    "table",
    "divider",
}


def _walk_blocks(blocks: list[dict], depth: int = 1) -> tuple[int, int, int, list[str]]:
    count = 0
    max_depth = 0
    max_cols = 0
    errors: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            errors.append("block is not an object")
            continue
        btype = block.get("type")
        if btype not in _ALLOWED_BLOCK_TYPES:
            errors.append(f"unsupported block type: {btype!r}")
        count += 1
        max_depth = max(max_depth, depth)
        if btype == "blockquote" or btype == "details":
            sub = block.get("blocks")
            if not isinstance(sub, list):
                errors.append(f"{btype}.blocks must be a list")
            else:
                c, d, cols, e = _walk_blocks(sub, depth + 1)
                count += c
                max_depth = max(max_depth, d)
                max_cols = max(max_cols, cols)
                errors.extend(e)
        if btype == "list":
            items = block.get("items")
            if not isinstance(items, list):
                errors.append("list.items must be a list")
            else:
                for item in items:
                    count += 1
                    max_depth = max(max_depth, depth + 1)
                    if not isinstance(item, dict) or not isinstance(item.get("blocks"), list):
                        errors.append("list item must contain blocks")
                        continue
                    c, d, cols, e = _walk_blocks(item["blocks"], depth + 2)
                    count += c
                    max_depth = max(max_depth, d)
                    max_cols = max(max_cols, cols)
                    errors.extend(e)
        if btype == "table":
            cells = block.get("cells")
            if not isinstance(cells, list) or not cells:
                errors.append("table.cells must be a non-empty list")
            else:
                for row in cells:
                    count += 1
                    if not isinstance(row, list):
                        errors.append("table row must be a list")
                        continue
                    max_cols = max(max_cols, len(row))
    return count, max_depth, max_cols, errors


def measure_message(message: dict) -> dict[str, Any]:
    """Local preflight for the native Rich Message contract."""
    errors: list[str] = []
    if not isinstance(message, dict):
        return {"blocks": 0, "chars": 0, "depth": 0, "max_columns": 0, "errors": ["not an object"]}
    present = [k for k in ("blocks", "html", "markdown") if message.get(k) is not None]
    if len(present) != 1:
        errors.append("exactly one of blocks, html, markdown is required")
    blocks = message.get("blocks")
    count = chars = depth = cols = 0
    if blocks is not None:
        if not isinstance(blocks, list):
            errors.append("blocks must be a list")
        else:
            count, depth, cols, walk_errors = _walk_blocks(blocks)
            errors.extend(walk_errors)
            if not message.get("skip_entity_detection"):
                errors.append("skip_entity_detection must be true")
    chars = len(visible_text(message))
    if count > MAX_BLOCKS:
        errors.append(f"too many blocks: {count} > {MAX_BLOCKS}")
    if chars > MAX_CHARS:
        errors.append(f"too many characters: {chars} > {MAX_CHARS}")
    if depth > MAX_DEPTH:
        errors.append(f"too deep: {depth} > {MAX_DEPTH}")
    if cols > MAX_COLS:
        errors.append(f"too many table columns: {cols} > {MAX_COLS}")
    return {
        "blocks": count,
        "chars": chars,
        "depth": depth,
        "max_columns": cols,
        "errors": errors,
    }


def valid_message(message: dict) -> bool:
    return not measure_message(message)["errors"]


def _fits(blocks: list[dict], max_blocks: int = MAX_BLOCKS, max_chars: int = MAX_CHARS) -> bool:
    m = measure_message({"blocks": blocks, "skip_entity_detection": True})
    return m["blocks"] <= max_blocks and m["chars"] <= max_chars and not m["errors"]


def _split_text(text: str, limit: int) -> list[str]:
    text = str(text)
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = max(rest.rfind("\n", 0, limit + 1), rest.rfind(" ", 0, limit + 1))
        if cut < max(1, limit // 2):
            cut = limit
        if cut <= 0:
            cut = limit
        chunks.append(rest[:cut])
        rest = rest[cut:]
        if rest.startswith(" ") and chunks:
            # Keep the separator at the start of the continuation so no text is lost.
            pass
    if rest:
        chunks.append(rest)
    return chunks


def _split_inline_nodes(nodes: list, limit: int) -> list[list]:
    """Split inline RichText nodes without dropping bold/url wrappers."""
    runs: list[tuple[tuple[dict, ...], str]] = []

    def walk(node: Any, wrappers: tuple[dict, ...]) -> None:
        if isinstance(node, str):
            runs.append((wrappers, node))
        elif isinstance(node, list):
            for child in node:
                walk(child, wrappers)
        elif isinstance(node, dict):
            own = {k: v for k, v in node.items() if k != "text"}
            text = node.get("text")
            if isinstance(text, str):
                runs.append((wrappers + (own,), text))
            elif isinstance(text, (list, dict)):
                walk(text, wrappers + (own,))
            else:
                runs.append((wrappers, inline_text(node)))

    for n in nodes:
        walk(n, ())
    out: list[list] = []
    cur: list = []
    cur_len = 0
    for wrappers, text in runs:
        pos = 0
        while pos < len(text):
            room = limit - cur_len
            if room <= 0:
                out.append(cur)
                cur, cur_len = [], 0
                room = limit
            piece = text[pos : pos + room]
            if len(piece) < len(text) - pos and not wrappers and " " in piece:
                cut = piece.rfind(" ")
                if cut > max(0, len(piece) // 2):
                    piece = piece[: cut + 1]
            node: Any = piece
            for wrapper in reversed(wrappers):
                wrapped = dict(wrapper)
                wrapped["text"] = node
                node = wrapped
            if isinstance(node, str) and cur and isinstance(cur[-1], str):
                cur[-1] += node
            else:
                cur.append(node)
            cur_len += len(piece)
            pos += len(piece)
    if cur:
        out.append(cur)
    return out


def _split_paragraph_like(block: dict, max_chars: int, max_blocks: int) -> list[dict]:
    text = block.get("text", "")
    if isinstance(text, str):
        pieces = _split_text(text, max(1, max_chars - 16))
        out = []
        for piece in pieces:
            nb = deepcopy(block)
            nb["text"] = piece
            out.append(nb)
        return out
    if isinstance(text, list):
        pieces = _split_inline_nodes(text, max(1, max_chars - 16))
        out = []
        for nodes in pieces:
            nb = deepcopy(block)
            nb["text"] = nodes[0] if len(nodes) == 1 and isinstance(nodes[0], str) else nodes
            out.append(nb)
        return out
    return [deepcopy(block)]


def _split_blocks_simple(blocks: list[dict], max_blocks: int, max_chars: int) -> list[list[dict]]:
    groups: list[list[dict]] = []
    cur: list[dict] = []
    for block in blocks:
        if _fits([block], max(1, max_blocks), max_chars):
            if cur and not _fits([*cur, block], max_blocks, max_chars):
                groups.append(cur)
                cur = []
            cur.append(block)
            continue
        if cur:
            groups.append(cur)
            cur = []
        for piece in _split_oversized_block(block, max_blocks, max_chars):
            piece_group = [piece]
            if not _fits(piece_group, max_blocks, max_chars):
                # Last resort for a pathological leaf: split its visible text
                # into paragraphs.  No content is discarded.
                txt = visible_text(piece)
                for chunk in _split_text(txt, max(1, max_chars - 16)):
                    groups.append([{"type": "paragraph", "text": chunk}])
            elif cur and not _fits([*cur, piece], max_blocks, max_chars):
                groups.append(cur)
                cur = [piece]
            else:
                cur.append(piece)
    if cur:
        groups.append(cur)
    return groups


def _split_oversized_block(block: dict, max_blocks: int, max_chars: int) -> list[dict]:
    btype = block.get("type")
    if btype in ("paragraph", "heading"):
        return _split_paragraph_like(block, max_chars, max_blocks)
    if btype == "blockquote":
        inner_groups = _split_blocks_simple(
            list(block.get("blocks") or []), max(1, max_blocks - 1), max(1, max_chars - 20)
        )
        return [{"type": "blockquote", "blocks": g} for g in inner_groups]
    if btype == "details":
        summary = block.get("summary", "")
        summary_len = len(inline_text(summary))
        inner_groups = _split_blocks_simple(
            list(block.get("blocks") or []),
            max(1, max_blocks - 1),
            max(1, max_chars - summary_len - 40),
        )
        out: list[dict] = []
        for idx, g in enumerate(inner_groups):
            sm = summary if idx == 0 else (f"{inline_text(summary)} · продолжение {idx + 1}")
            if not isinstance(sm, str):
                sm = inline_text(sm)
            candidate = {"type": "details", "summary": sm, "blocks": g}
            if _fits([candidate], max_blocks, max_chars):
                out.append(candidate)
            else:
                # Reduce inner content further if the repeated summary pushed it over.
                sub = _split_blocks_simple(
                    g, max(1, max_blocks - 2), max(1, max_chars - len(sm) - 60)
                )
                for j, sg in enumerate(sub):
                    out.append(
                        {
                            "type": "details",
                            "summary": sm if j == 0 else f"{sm} · {j + 1}",
                            "blocks": sg,
                        }
                    )
        return out
    if btype == "list":
        items = list(block.get("items") or [])
        groups: list[list[dict]] = []
        cur: list[dict] = []
        for item in items:
            ib = list(item.get("blocks") or [])
            flags = {k: v for k, v in item.items() if k != "blocks"}
            if not _fits([block_with_items([{**flags, "blocks": ib}])], max_blocks, max_chars):
                if cur:
                    groups.append(cur)
                    cur = []
                pieces = _split_blocks_simple(ib, max(1, max_blocks - 2), max(1, max_chars - 20))
                for idx, piece in enumerate(pieces):
                    nf = (
                        dict(flags)
                        if idx == 0
                        else {k: v for k, v in flags.items() if k != "is_checked"}
                    )
                    if idx > 0 and "has_checkbox" in nf:
                        nf["has_checkbox"] = False
                    if cur and not _fits(
                        [list_block(cur + [{**nf, "blocks": piece}])], max_blocks, max_chars
                    ):
                        groups.append(cur)
                        cur = [{**nf, "blocks": piece}]
                    else:
                        cur.append({**nf, "blocks": piece})
                continue
            candidate_items = [*cur, {**flags, "blocks": ib}]
            if cur and not _fits([list_block(candidate_items)], max_blocks, max_chars):
                groups.append(cur)
                cur = [{**flags, "blocks": ib}]
            else:
                cur.append({**flags, "blocks": ib})
        if cur:
            groups.append(cur)
        return [list_block(g) for g in groups]
    if btype == "table":
        rows = list(block.get("cells") or [])
        if not rows:
            return [deepcopy(block)]
        header = rows[0] if rows and any(c.get("is_header") for c in rows[0]) else None
        groups: list[list] = []
        cur: list = []
        for row in rows:
            if cur and not _fits([table_block([*cur, row], block)], max_blocks, max_chars):
                groups.append(cur)
                cur = []
            if not _fits([table_block([row], block)], max_blocks, max_chars):
                if cur:
                    groups.append(cur)
                    cur = []
                # A single row with extremely long cells: split cell text into
                # continuation rows, preserving every character.
                split_rows = _split_table_row(row, max_chars - 80)
                for sr in split_rows:
                    if cur and not _fits([table_block([*cur, sr], block)], max_blocks, max_chars):
                        groups.append(cur)
                        cur = [sr]
                    else:
                        cur.append(sr)
                continue
            cur.append(row)
        if cur:
            groups.append(cur)
        out = []
        for g in groups:
            if header is not None and g and g[0] is not header and not any(x == header for x in g):
                g = [header, *g]
            out.append(table_block(g, block))
        return out
    if btype == "divider":
        return [deepcopy(block)]
    return _split_paragraph_like(
        {"type": "paragraph", "text": visible_text(block)}, max_chars, max_blocks
    )


def list_block(items: list[dict]) -> dict:
    return {"type": "list", "items": items}


def block_with_items(items: list[dict]) -> dict:
    return {"type": "list", "items": items}


def table_block(rows: list[list[dict]], source: dict) -> dict:
    return {
        "type": "table",
        "cells": deepcopy(rows),
        "is_bordered": source.get("is_bordered", True),
        "is_compact": source.get("is_compact", True),
    }


def _split_table_row(row: list[dict], limit: int) -> list[list[dict]]:
    if len(visible_text({"cells": [row]})) <= limit:
        return [row]
    cells = deepcopy(row)
    # Split the longest cell first; empty continuation cells keep the grid.
    rows: list[list[dict]] = []
    chunks_per_cell: list[list[str]] = []
    for cell in cells:
        txt = inline_text(cell.get("text", ""))
        chunks_per_cell.append(_split_text(txt, max(100, limit // max(1, len(cells)))))
    height = max(len(c) for c in chunks_per_cell)
    for idx in range(height):
        new_row = deepcopy(cells)
        for col, parts in enumerate(chunks_per_cell):
            new_row[col]["text"] = parts[idx] if idx < len(parts) else ""
        rows.append(new_row)
    return rows


def split_blocks_to_fit(
    blocks: list[dict],
    *,
    max_blocks: int = MAX_BLOCKS,
    max_chars: int = MAX_CHARS,
    repeat: dict | None = None,
) -> list[list[dict]]:
    """Split a flat block sequence into ordered groups that fit the limit."""
    groups: list[list[dict]] = []
    cur: list[dict] = []
    for block in blocks:
        if _fits([block], max_blocks, max_chars):
            if cur and not _fits([*cur, block], max_blocks, max_chars):
                groups.append(cur)
                cur = []
            cur.append(block)
            continue
        if cur:
            groups.append(cur)
            cur = []
        for piece in _split_oversized_block(block, max_blocks, max_chars):
            if not _fits([piece], max_blocks, max_chars):
                for para in _split_paragraph_like(
                    {"type": "paragraph", "text": visible_text(piece)}, max_chars, max_blocks
                ):
                    if cur and not _fits([*cur, para], max_blocks, max_chars):
                        groups.append(cur)
                        cur = [para]
                    else:
                        cur.append(para)
            elif cur and not _fits([*cur, piece], max_blocks, max_chars):
                groups.append(cur)
                cur = [piece]
            else:
                cur.append(piece)
    if cur:
        groups.append(cur)
    return groups


def pack_units(
    header_blocks: list[dict],
    units: list[dict],
    footer_blocks: list[dict] | None,
    *,
    continuation_factory: Callable[[str], list[dict]],
) -> list[dict]:
    """Pack semantic units into the minimum number of ordered Rich messages.

    Each unit is ``{"blocks": [...], "section": str|None, "repeat": block|None,
    "opens_section": bool}``.  Sections are repeated at message boundaries and
    oversized cards/questions repeat their title on continuation pieces.
    """
    units = list(units)
    if footer_blocks:
        units.append({"blocks": list(footer_blocks), "section": None, "repeat": None})

    def prefix(part_index: int) -> list[dict]:
        if part_index == 0:
            return list(header_blocks)
        return continuation_factory(PLACEHOLDER)

    def fits_part(part_index: int, body: list[dict]) -> bool:
        return _fits([*prefix(part_index), *body])

    part_index = 0
    part_bodies: list[list[dict]] = [[]]
    part_sections: list[str | None] = [None]

    def place(
        blocks: list[dict],
        section: str | None,
        repeat: dict | None,
        opens_section: bool,
        allow_split: bool = True,
    ) -> None:
        nonlocal part_index
        # Keep section context visible in a continuation message.
        extras: list[dict] = []
        if opens_section:
            # The heading block is the first block; remember its context.
            head = blocks[0] if blocks else None
            new_section = inline_text(head.get("text", "")) if isinstance(head, dict) else None
        else:
            new_section = section
            body = part_bodies[part_index]
            if new_section and part_sections[part_index] != new_section:
                extras.append({"type": "heading", "text": new_section, "size": 2})
            if repeat is not None:
                if not body and not extras:
                    pass
                if not (blocks and blocks[0] == repeat):
                    extras.append(repeat)
        candidate = [*part_bodies[part_index], *extras, *blocks]
        if fits_part(part_index, candidate):
            part_bodies[part_index] = candidate
            if opens_section or new_section:
                part_sections[part_index] = new_section
            return
        # If the unit itself cannot fit even in an empty message, divide it
        # before deciding whether the first piece can use remaining space.
        if allow_split:
            fresh_prefix = prefix(0 if part_index == 0 else 1)
            fresh_extras: list[dict] = []
            if not opens_section and section:
                fresh_extras.append({"type": "heading", "text": section, "size": 2})
            alone = [*fresh_prefix, *fresh_extras, *blocks]
            if not _fits(alone):
                groups = split_blocks_to_fit(
                    blocks, max_blocks=MAX_BLOCKS - 8, max_chars=MAX_CHARS - 2200
                )
                if len(groups) == 1 and groups[0] == blocks:
                    groups = split_blocks_to_fit(
                        blocks, max_blocks=MAX_BLOCKS - 12, max_chars=MAX_CHARS - 5000
                    )
                for idx, group in enumerate(groups):
                    rep = repeat if idx > 0 else None
                    if (
                        idx > 0
                        and repeat is None
                        and isinstance(blocks[0], dict)
                        and blocks[0].get("type") == "heading"
                    ):
                        rep = blocks[0]
                    place(group, section, rep, False, allow_split=False)
                return
        if part_bodies[part_index]:
            part_index += 1
            part_bodies.append([])
            part_sections.append(None)
            place(blocks, section, repeat, opens_section, allow_split)
            return
        # Defensive terminal fallback: split as paragraphs, never truncate.
        if not allow_split:
            groups = split_blocks_to_fit(
                blocks, max_blocks=MAX_BLOCKS - 12, max_chars=MAX_CHARS - 5000
            )
            for group in groups:
                if fits_part(part_index, [*part_bodies[part_index], *group]):
                    part_bodies[part_index] = [*part_bodies[part_index], *group]
                else:
                    part_index += 1
                    part_bodies.append(group)
                    part_sections.append(section if not opens_section else None)
            return
        groups = split_blocks_to_fit(blocks, max_blocks=MAX_BLOCKS - 12, max_chars=MAX_CHARS - 5000)
        for group in groups:
            place(group, section, None, False, allow_split=False)

    for unit in units:
        place(
            list(unit.get("blocks") or []),
            unit.get("section"),
            unit.get("repeat"),
            bool(unit.get("opens_section")),
        )

    n = len(part_bodies)
    messages: list[dict] = []
    for idx, body in enumerate(part_bodies):
        head = list(header_blocks) if idx == 0 else continuation_factory(f"{idx + 1} из {n}")
        message = {"blocks": [*head, *body], "skip_entity_detection": True}
        errors = measure_message(message)["errors"]
        if errors:
            # Should be unreachable; if a boundary calculation was tight,
            # split this part once more without dropping content.
            groups = split_blocks_to_fit(
                body, max_blocks=MAX_BLOCKS - 10, max_chars=MAX_CHARS - 3000
            )
            for group in groups:
                messages.append({"blocks": [*head, *group], "skip_entity_detection": True})
        else:
            messages.append(message)
    return messages
