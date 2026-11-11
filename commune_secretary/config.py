"""Конфигурация из переменных окружения. Никаких секретов в коде и в Git."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: str = ".env") -> None:
    """Мини-парсер .env: KEY=VALUE, комментарии, кавычки. Не переопределяет существующие."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class Settings:
    bot_token: str | None
    target_chat_id: int | None
    target_thread_id: int | None
    db_path: str
    tz: str
    llm_mode: str  # auto | real | mock
    llm_api_base: str
    llm_api_key: str
    llm_model: str
    llm_timeout: float
    use_rich: str  # auto | off | on
    live_confirmed: bool
    log_level: str

    @classmethod
    def from_env(cls, env: dict | None = None, dotenv: bool = True) -> "Settings":
        e = dict(os.environ if env is None else env)
        if dotenv and env is None:
            _load_dotenv()
            e = dict(os.environ)
        elif dotenv:
            # для тестов: не трогаем реальный os.environ
            pass
        return cls(
            bot_token=e.get("SECRETARY_BOT_TOKEN") or None,
            target_chat_id=int(e["SECRETARY_TARGET_CHAT_ID"]) if e.get("SECRETARY_TARGET_CHAT_ID") else None,
            target_thread_id=int(e["SECRETARY_TARGET_THREAD_ID"]) if e.get("SECRETARY_TARGET_THREAD_ID") else None,
            db_path=e.get("SECRETARY_DB_PATH") or "data/secretary.db",
            tz=e.get("SECRETARY_TZ") or "Europe/Moscow",
            llm_mode=(e.get("SECRETARY_LLM_MODE") or "auto").lower(),
            llm_api_base=e.get("SECRETARY_LLM_API_BASE") or "https://api.openai.com/v1",
            llm_api_key=e.get("SECRETARY_LLM_API_KEY") or "",
            llm_model=e.get("SECRETARY_LLM_MODEL") or "gpt-4o-mini",
            llm_timeout=float(e.get("SECRETARY_LLM_TIMEOUT") or 60),
            use_rich=(e.get("SECRETARY_USE_RICH") or "auto").lower(),
            live_confirmed=(e.get("SECRETARY_LIVE") or "").strip().lower() == "yes",
            log_level=e.get("SECRETARY_LOG_LEVEL") or "INFO",
        )

    @property
    def telegram_ready(self) -> bool:
        return bool(self.bot_token and self.target_chat_id is not None and self.target_thread_id is not None)

    @property
    def llm_wants_real(self) -> bool:
        return self.llm_mode == "real" or (self.llm_mode == "auto" and bool(self.llm_api_key))
