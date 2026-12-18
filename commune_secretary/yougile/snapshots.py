"""Воспроизводимые снимки исходных данных (ТЗ §11).

Снимок = самодостаточный JSON: версия схемы, версия адаптера, идентификаторы,
данные, маркировка происхождения (real/synthetic), полнота, ошибки, контрольная
сумма содержимого. Запись атомарная; предыдущие снимки не перезаписываются.
Секреты запрещены (тесты проверяют отсутствие токенов).

Время — только через инжектируемый now_provider/SystemClock (правило clock.py),
поэтому повторная обработка исторического снимка не зависит от текущих часов
(ТЗ §11.3).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from commune_secretary.clock import SystemClock

SNAPSHOT_SCHEMA_VERSION = "1.0"
ADAPTER_VERSION = "0.2.0-alpha1"


def _jsonable(obj: Any) -> Any:
    """Рекурсивное приведение к JSON-совместимому виду (dataclass/datetime/enum)."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, datetime):
        return obj.isoformat()
    if is_dataclass(obj) and not isinstance(obj, type):
        return {k: _jsonable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if (
        not isinstance(obj, type) and hasattr(obj, "value") and hasattr(obj, "name")
    ):  # StrEnum и подобные
        return obj.value
    return str(obj)


def canonical_json(payload: Any) -> str:
    """Каноническая сериализация для контрольной суммы (стабильный порядок)."""
    return json.dumps(_jsonable(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def content_sha256(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class SnapshotStore:
    """Сохранение и загрузка снимков (ТЗ §11.2–11.3).

    now_provider — инжектируемое время (правило clock.py); по умолчанию
    передаётся извне. Для записи в реальном времени вызывающий передаёт
    SystemClock-подобный провайдер.
    """

    def __init__(self, directory: str | Path, now_provider: Callable[[], datetime] | None = None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        # инжектируемое время; по умолчанию — SystemClock проекта (правило clock.py)
        self._now = now_provider or (lambda: SystemClock().now())

    def build_snapshot(
        self,
        *,
        source_kind: str,
        meeting_date: str | None,
        config_payload: dict,
        meeting_page: dict | None,
        board_events: list[dict],
        tasks: dict[str, dict],
        task_histories: dict[str, list[dict]],
        sticker_definitions: list[dict],
        completeness: dict,
        errors: list[dict],
        created_at: datetime | None = None,
        timezone_name: str = "Europe/Moscow",
        time_metadata: dict | None = None,
        extra: dict | None = None,
    ) -> dict:
        """Собрать структуру снимка с контрольной суммой содержимого.

        source_kind — обязательная маркировка происхождения (ТЗ §11.1):
        real_yougile | normalized_real | reconstructed_fixture | synthetic.
        time_metadata — происхождение времени (ТЗ Q1 §C): попадает в снимок
        и контрольную сумму; снимки без него при чтении считаются старыми.
        """
        created = created_at or self._now()
        content = {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "adapter_version": ADAPTER_VERSION,
            "source_kind": source_kind,
            "created_at_utc": created.isoformat(),
            "timezone": timezone_name,
            "config": config_payload,
            "meeting": {"date": meeting_date, "page": meeting_page},
            "board_events": board_events,
            "tasks": tasks,
            "task_histories": task_histories,
            "sticker_definitions": sticker_definitions,
            "completeness": completeness,
            "errors": errors,
        }
        if time_metadata is not None:
            content["time_metadata"] = time_metadata
        if extra:
            content["extra"] = extra
        snapshot = dict(content)
        snapshot["content_sha256"] = content_sha256(content)
        return snapshot

    def save(self, snapshot: dict, *, meeting_date: str | None = None) -> Path:
        """Атомарная запись снимка без перезаписи предыдущих.

        Имя: <дата>_<UTC-время>_<счётчик>.json. Если снимок с той же
        контрольной суммой уже существует, возвращается существующий файл
        (повторная запись не создаёт дубликат). Отсутствующая контрольная
        сумма вычисляется при записи.
        """
        if not snapshot.get("content_sha256"):
            content = {k: v for k, v in snapshot.items() if k != "content_sha256"}
            snapshot = dict(snapshot)
            snapshot["content_sha256"] = content_sha256(content)
        digest = snapshot["content_sha256"]
        existing = self.find_by_checksum(digest)
        if existing is not None:
            return existing

        stamp = self._now().strftime("%Y%m%dT%H%M%S")
        base = (meeting_date or snapshot.get("meeting", {}).get("date") or "unknown").replace(
            "-", ""
        )
        seq = 1
        while True:
            path = self.directory / f"{base}_{stamp}_{seq:02d}.json"
            if not path.exists():
                break
            seq += 1
        fd, tmp = tempfile.mkstemp(dir=self.directory, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(_jsonable(snapshot), f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)  # атомарная замена
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        os.chmod(path, 0o600)  # локальные исследовательские файлы — ограниченный доступ
        return path

    def find_by_checksum(self, digest: str) -> Path | None:
        if not digest:
            return None
        for p in sorted(self.directory.glob("*.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if data.get("content_sha256") == digest:
                return p
        return None

    def load(
        self, path: str | Path, *, supported_versions: tuple[str, ...] = (SNAPSHOT_SCHEMA_VERSION,)
    ) -> dict:
        """Загрузка снимка с проверкой контрольной суммы и версии схемы."""
        from .errors import SnapshotChecksumMismatchError, SnapshotSchemaUnsupportedError

        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8"))
        version = data.get("schema_version")
        if version not in supported_versions:
            raise SnapshotSchemaUnsupportedError(
                f"snapshot schema {version!r} not supported", schema_version=version
            )
        stored = data.get("content_sha256")
        content = {k: v for k, v in data.items() if k != "content_sha256"}
        if stored and content_sha256(content) != stored:
            raise SnapshotChecksumMismatchError(f"snapshot checksum mismatch: {p}")
        return data

    def list_snapshots(self) -> list[Path]:
        return sorted(self.directory.glob("*.json"))


def assert_no_secrets(snapshot: dict) -> list[str]:
    """Проверка снимка на отсутствие секретов (ТЗ §11.1, тесты §31.2).

    Возвращает список найденных подозрительных путей (пустой — чисто).
    Ищем по ключам и строковым значениям типичные маркеры токенов.
    """
    forbidden_keys = {
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "bearer",
        "secret",
        "api_key",
        "password",
    }
    found: list[str] = []

    def walk(obj: Any, path: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if kl in forbidden_keys and v not in (None, "", False):
                    found.append(f"{path}.{k}")
                else:
                    walk(v, f"{path}.{k}")
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                walk(v, f"{path}[{i}]")
        elif isinstance(obj, str):
            low = obj.lower()
            if low.startswith("bearer ") or "yougile_mcp_token=" in low:
                found.append(path)

    walk(snapshot, "$")
    return found
