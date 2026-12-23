"""Безопасное преобразование HTML-фрагментов описаний в читаемый текст.

Используется только на границе отображения: исходные source_text, модели,
хэши и evidence не изменяются. Парсер стандартной библиотеки; скрипты и
стили не исполняются и их содержимое не выводится.
"""

from __future__ import annotations

import html as _html
import re
from html.parser import HTMLParser

# Разметкой считаем только известные HTML-теги. Обычный текст с угловыми
# скобками (<ID>, <https://...>, "A < B") не должен исчезать как «тег».
_HTML_TAG_RE = re.compile(
    r"</?(?:p|div|section|article|br|li|ul|ol|tr|td|th|table|b|strong|i|em|u|s|span|a|"
    r"h[1-6]|blockquote|pre|code|script|style)\b[^<>]*>",
    re.IGNORECASE,
)

_BLOCK_TAGS = {
    "p",
    "div",
    "section",
    "article",
    "br",
    "li",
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
_SKIP_TAGS = {"script", "style"}
_CELL_TAGS = {"td", "th"}
_KNOWN_TAGS = _BLOCK_TAGS | {
    "table",
    "td",
    "th",
    "ul",
    "ol",
    "b",
    "strong",
    "i",
    "em",
    "u",
    "s",
    "span",
    "a",
    "code",
}


class _ReadableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t in _KNOWN_TAGS:
            if t in _CELL_TAGS and self.parts and not self.parts[-1].endswith((" ", "\n", "\t")):
                # Соседние ячейки таблицы не должны склеиваться в одно слово/число.
                self.parts.append(" ")
            if t in _BLOCK_TAGS:
                if self.parts and not self.parts[-1].endswith("\n"):
                    self.parts.append("\n")
                if t == "li":
                    self.parts.append("- ")
            return
        # неизвестный «тег» — это обычный текст (<ID>, <https://...> и т.п.)
        self.parts.append(self.get_starttag_text() or f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs) -> None:  # noqa: ANN001
        t = tag.lower()
        if self._skip_depth:
            return
        if t in _KNOWN_TAGS:
            if t in _BLOCK_TAGS:
                self.parts.append("\n")
            return
        self.parts.append(self.get_starttag_text() or f"<{tag}/>")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if t in _KNOWN_TAGS:
            if t in _BLOCK_TAGS and self.parts and not self.parts[-1].endswith("\n"):
                self.parts.append("\n")
            return
        self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def html_to_readable(text: str | None) -> str:
    """HTML -> читаемый текст: абзацы/переносы сохраняются, сущности декодируются.

    Обычный текст и Markdown без HTML-тегов возвращаются без смысловых
    изменений (нормализуются только лишние пустые строки по краям).
    """
    if not text:
        return ""
    if not _HTML_TAG_RE.search(text):
        # обычный текст: декодируем только явные сущности с ';', не трогая
        # угловые скобки и параметры URL вида ?a=1&copy=2
        if "&" not in text:
            return text
        return re.sub(
            r"&(?:#[0-9]+|#[xX][0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);",
            lambda m: _html.unescape(m.group(0)),
            text,
        )
    p = _ReadableParser()
    p.feed(text)
    p.close()
    raw = "".join(p.parts)
    lines = [line.rstrip() for line in raw.splitlines()]
    out: list[str] = []
    for line in lines:
        if line.strip() == "":
            if out and out[-1] != "":
                out.append("")
        else:
            out.append(line)
    while out and out[-1] == "":
        out.pop()
    return "\n".join(out).strip("\n")
