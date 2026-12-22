"""Pure Telegram Rich Message block constructors; no I/O or HTML parsing."""

from __future__ import annotations

from urllib.parse import urlsplit


def bold(text):
    return {"type": "bold", "text": str(text)}


def para(text):
    return {"type": "paragraph", "text": text}


def heading(text, size=2):
    return {"type": "heading", "text": text, "size": size}


def divider():
    return {"type": "divider"}


def quote(text):
    return {"type": "blockquote", "blocks": [para(str(text))]}


def details(summary, blocks):
    return {"type": "details", "summary": summary, "blocks": list(blocks)}


def title_link(title, url, public_id=None, *, strong=True):
    """Only a validated YouGile card URL; never display raw technical IDs."""
    import re

    uuid_re = re.compile(
        r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
    )
    tech_re = re.compile(r"^(?:tg|telegram|tg_user|user|uid|id)\s*:\s*\d+$", re.I)

    def clean(value):
        s = str(value or "").strip()
        if (
            uuid_re.fullmatch(s)
            or tech_re.fullmatch(s)
            or re.fullmatch(r"\d{5,}", s)
            or s.startswith(("yougile:", "yougile_user:"))
        ):
            return ""
        return s

    raw_pid = clean(public_id)
    valid_pid = raw_pid if re.fullmatch(r"(?=.*[A-Z])[A-Z0-9][A-Z0-9_-]*-[0-9]+", raw_pid) else None
    title = clean(title) or valid_pid or "Карточка недоступна"
    ok = False
    try:
        u = urlsplit(url or "")
        ok = bool(
            u.scheme == "https"
            and u.hostname in {"yougile.com", "ru.yougile.com", "rf.yougile.com"}
            and not u.username
            and not u.password
            and u.port is None
            and not u.query
            and re.fullmatch(r"/team/[A-Za-z0-9_-]+/?", u.path)
            and re.fullmatch(r"(?=.*[A-Z])[A-Z0-9][A-Z0-9_-]*-[0-9]+", u.fragment)
            and valid_pid is not None
            and u.fragment == valid_pid
        )
    except (ValueError, TypeError):
        pass
    if ok:
        return {"type": "url", "text": bold(title) if strong else title, "url": url}
    label = title + (f" ({valid_pid})" if valid_pid and valid_pid != title else "")
    return bold(label) if strong else label


def rich(blocks):
    return {"blocks": list(blocks), "skip_entity_detection": True}


def visible_text(node):
    """All text including collapsed content; no URL/technical metadata."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "\n".join(visible_text(v) for v in node)
    if not isinstance(node, dict):
        return ""
    if node.get("type") in ("bold", "url", "italic"):
        return inline_text(node)
    out = []
    if "text" in node:
        out.append(inline_text(node["text"]))
    if "summary" in node:
        out.append(inline_text(node["summary"]))
    if node.get("type") == "list":
        for item in node.get("items", []):
            prefix = (
                "[x] " if item.get("is_checked") else "[ ] " if item.get("has_checkbox") else "• "
            )
            out.append(prefix + visible_text(item.get("blocks", [])))
    if "cells" in node:
        out.extend(" | ".join(inline_text(c.get("text", "")) for c in row) for row in node["cells"])
    if "blocks" in node:
        out.append(visible_text(node["blocks"]))
    return "\n".join(out)


def inline_text(node):
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(inline_text(v) for v in node)
    if isinstance(node, dict):
        return inline_text(node.get("text", ""))
    return ""


def block_count(blocks):
    """Count nested blocks, list items and table rows (not inline text nodes)."""
    count = 0
    for b in blocks:
        count += 1
        count += block_count(b.get("blocks", []))
        for i in b.get("items", []):
            count += 1 + block_count(i.get("blocks", []))
        count += len(b.get("cells", []))
    return count


def rich_size(message):
    return block_count(message["blocks"]), len(visible_text(message))


def exceeds_limits(message):
    blocks, chars = rich_size(message)
    return blocks > 500 or chars > 32768
