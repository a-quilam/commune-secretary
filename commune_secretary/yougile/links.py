"""Единственный источник ссылок на карточки YouGile (ТЗ Q3 §A, ГорСек §6.1).

Нормативные чистые функции: проверка ссылки-примера по allowlist хостов и
повторная валидация сохранённой team base при каждом построении ссылки.
Фиктивные ссылки не генерируются: нет подтверждённой базы — ссылки нет,
в пользовательском тексте остаётся публичный ID с нейтральной подписью
«Ссылка не подтверждена».
"""

from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import urlsplit

# ТЗ §6.1: только официальные домены YouGile; поддомены не разрешены
ALLOWED_YOUGILE_HOSTS = frozenset({"yougile.com", "ru.yougile.com", "rf.yougile.com"})

# /team/<slug> с необязательным слешем на конце (fullmatch)
TEAM_PATH_RE = re.compile(r"/team/[A-Za-z0-9_-]+/?")
# публичный ID карточки, например RNDM-123 (fullmatch)
PUBLIC_ID_RE = re.compile(r"(?=.*[A-Z])[A-Z0-9][A-Z0-9_-]*-[0-9]+")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TECH_PID_RE = re.compile(r"^(?:tg|telegram|tg_user|user|uid|id)\s*:\s*\d+$", re.I)


def valid_public_id(value: str | None) -> bool:
    s = str(value or "").strip()
    return bool(
        PUBLIC_ID_RE.fullmatch(s) and not _UUID_RE.fullmatch(s) and not _TECH_PID_RE.fullmatch(s)
    )


# происхождение team base (ТЗ §A): подтверждённая ссылка владельца /
# подтверждение через UI / непроверенное значение по умолчанию
TEAM_BASE_PROVENANCES = ("owner_copied_link", "ui_confirmed", "unverified")

NO_LINK_LABEL = "Ссылка не подтверждена"


def _base_parts_ok(parts) -> bool:
    """Общая валидация базовой части URL: https, allowlist, без userinfo/port/query."""
    if parts.scheme != "https":
        return False
    if parts.hostname not in ALLOWED_YOUGILE_HOSTS:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    try:
        port = parts.port
    except ValueError:
        # urlsplit не валидирует порт при разборе: нечисловой или вне 0-65535
        # порт падает при обращении; невалидный base — это «не подтверждено»,
        # а не исключение (договорённость: иначе None)
        return False
    if port is not None:
        return False
    return not parts.query


def verified_team_base(example_url: str | None, expected_id: str | None) -> str | None:
    """Проверить ссылку-пример карточки и извлечь team base (ТЗ §6.1).

    Требования: https; host в allowlist; без userinfo/port/query; path
    fullmatch TEAM_PATH; expected_id fullmatch PUBLIC_ID; fragment ссылки
    совпадает с expected_id (карточка та самая). Иначе None — база не
    подтверждена, фиктивная ссылка не генерируется.
    """
    if not example_url or not expected_id:
        return None
    expected_id = str(expected_id)
    if not valid_public_id(expected_id):
        return None
    try:
        parts = urlsplit(example_url)
    except ValueError:
        return None
    if not _base_parts_ok(parts):
        return None
    if not parts.path or not TEAM_PATH_RE.fullmatch(parts.path):
        return None
    if parts.fragment != expected_id:
        return None
    slug = parts.path[len("/team/") :].rstrip("/")
    return f"https://{parts.hostname}/team/{slug}/"


def task_url(team_base: str | None, public_id: str | None) -> str | None:
    """Ссылка на карточку по team base и публичному ID (ТЗ §6.1).

    Повторная валидация base при КАЖДОМ вызове (scheme/host/userinfo/port/
    query/fragment/path) + PUBLIC_ID fullmatch. Иначе None.
    """
    if not team_base or not public_id:
        return None
    public_id = str(public_id)
    if not valid_public_id(public_id):
        return None
    try:
        parts = urlsplit(team_base)
    except ValueError:
        return None
    if not _base_parts_ok(parts):
        return None
    if parts.fragment:
        return None
    if not parts.path or not TEAM_PATH_RE.fullmatch(parts.path):
        return None
    slug = parts.path[len("/team/") :].rstrip("/")
    return f"https://{parts.hostname}/team/{slug}/#{public_id}"


def make_url_builder(team_base: str | None) -> Callable[[dict], str | None]:
    """Построитель ссылок для normalize_task — один для протокола и опросов.

    Принимает сырую форму карточки (API: taskId/publicId, снимок: public_id).
    Без подтверждённой базы возвращает None для любой карточки.
    """

    def build(raw: dict) -> str | None:
        if not isinstance(raw, dict):
            return None
        pid = raw.get("taskId") or raw.get("publicId") or raw.get("public_id")
        return task_url(team_base, str(pid) if pid else None)

    return build
