"""Конфигурация из переменных окружения. Никаких секретов в коде и в Git."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    """Понятная ошибка конфигурации (вместо трейсбека int()/float())."""


def _load_dotenv(path: str = ".env") -> None:
    """Мини-парсер .env: KEY=VALUE, комментарии, кавычки. Не переопределяет существующие."""
    p = Path(path)
    if not p.exists():
        return
    # utf-8-sig: BOM в начале файла не ломает первый ключ
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        # inline-комментарий после значения без кавычек отрезаем
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key and key not in os.environ:
            os.environ[key] = value


def _to_int(e: dict, key: str) -> int | None:
    raw = (e.get(key) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{key}={raw!r}: ожидается целое число") from None


def _to_float(e: dict, key: str, default: float) -> float:
    raw = (e.get(key) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{key}={raw!r}: ожидается число") from None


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
    # Тестовый режим (ручная проверка полного цикла): отдельный чат/топик и
    # единственный инициатор. Пустые значения — команды /test_* отключены.
    test_chat_id: int | None = None
    test_thread_id: int | None = None
    test_initiator_id: int | None = None
    # TEST_ONLY: обычный недельный цикл полностью отключён (ручная проверка,
    # пока единственная группа Telegram используется и как целевая, и как тестовая).
    test_only: bool = False
    # Явное разрешение слать личные опросы/whois ВСЕМ участникам тестовой сессии
    # при TEST_ONLY (по умолчанию — только инициатору теста, чтобы не беспокоить
    # реальных коммунаров тестовым протоколом).
    test_dm_all_members: bool = False
    # Админ (пакет D, §23–27): tg id администратора и требование подтверждения
    # регистрации новичков (admin_gate). Пустые значения — админ-функции отключены.
    admin_user_id: int | None = None
    require_admin_approval: bool = False
    # YouGile 0.2.0 pilot: legacy | shadow | pilot | delivery_hold.
    # legacy — неизменный прежний путь; shadow — артефакты без отправки;
    # pilot — побочные эффекты только для yougile_pilot_date;
    # delivery_hold — запрет новых внешних отправок, приём ответов сохранён.
    yougile_mode: str = "legacy"
    yougile_pilot_date: str = "2026-12-22"
    yougile_artifacts_dir: str = "data/yougile"
    yougile_user_map: str | None = None
    # Подтверждённая team base для ссылок на карточки YouGile (без trailing /).
    yougile_team_base: str | None = None
    # Постоянная еженедельная эксплуатация: цикл выбирается по календарю МСК
    # (вторник текущей недели), а не только по yougile_pilot_date.
    yougile_recurring: bool = False
    # Независимые контуры: A — протокол, B — персональные опросы.
    yougile_a_enabled: bool = True
    yougile_b_enabled: bool = True

    @property
    def test_mode_enabled(self) -> bool:
        """Тестовый режим активен, только если настроены ВСЕ три переменные."""
        return (
            self.test_chat_id is not None
            and self.test_thread_id is not None
            and self.test_initiator_id is not None
        )

    @classmethod
    def from_env(cls, env: dict | None = None, dotenv: bool = True) -> Settings:
        e = dict(os.environ if env is None else env)
        if dotenv and env is None:
            _load_dotenv()
            e = dict(os.environ)
        elif dotenv:
            # для тестов: не трогаем реальный os.environ
            pass
        llm_mode = (e.get("SECRETARY_LLM_MODE") or "auto").strip().lower()
        if llm_mode not in ("auto", "real", "mock"):
            raise ConfigError(f"SECRETARY_LLM_MODE={llm_mode!r}: допустимо auto|real|mock")
        use_rich = (e.get("SECRETARY_USE_RICH") or "auto").strip().lower()
        if use_rich not in ("auto", "on", "off"):
            raise ConfigError(f"SECRETARY_USE_RICH={use_rich!r}: допустимо auto|on|off")
        yougile_mode = (e.get("SECRETARY_YOUGILE_MODE") or "legacy").strip().lower()
        if yougile_mode not in ("legacy", "shadow", "pilot", "delivery_hold"):
            raise ConfigError(
                f"SECRETARY_YOUGILE_MODE={yougile_mode!r}: "
                "допустимо legacy|shadow|pilot|delivery_hold"
            )
        pilot_date = (e.get("SECRETARY_YOUGILE_PILOT_DATE") or "2026-12-22").strip()
        try:
            from datetime import date as _date

            _d = _date.fromisoformat(pilot_date)
            if _d.weekday() != 1:
                raise ValueError
        except ValueError:
            raise ConfigError(
                f"SECRETARY_YOUGILE_PILOT_DATE={pilot_date!r}: ожидается вторник YYYY-MM-DD"
            ) from None
        return cls(
            bot_token=e.get("SECRETARY_BOT_TOKEN") or None,
            target_chat_id=_to_int(e, "SECRETARY_TARGET_CHAT_ID"),
            target_thread_id=_to_int(e, "SECRETARY_TARGET_THREAD_ID"),
            db_path=e.get("SECRETARY_DB_PATH") or "data/secretary.db",
            tz=e.get("SECRETARY_TZ") or "Europe/Moscow",
            llm_mode=llm_mode,
            llm_api_base=e.get("SECRETARY_LLM_API_BASE") or "https://api.openai.com/v1",
            llm_api_key=e.get("SECRETARY_LLM_API_KEY") or "",
            llm_model=e.get("SECRETARY_LLM_MODEL") or "gpt-4o-mini",
            llm_timeout=_to_float(e, "SECRETARY_LLM_TIMEOUT", 60.0),
            use_rich=use_rich,
            live_confirmed=(e.get("SECRETARY_LIVE") or "").strip().lower() == "yes",
            test_only=(e.get("SECRETARY_TEST_ONLY") or "").strip().lower() == "yes",
            test_dm_all_members=(e.get("SECRETARY_TEST_DM_ALL") or "").strip().lower() == "yes",
            log_level=e.get("SECRETARY_LOG_LEVEL") or "INFO",
            test_chat_id=_to_int(e, "SECRETARY_TEST_CHAT_ID"),
            test_thread_id=_to_int(e, "SECRETARY_TEST_THREAD_ID"),
            test_initiator_id=_to_int(e, "SECRETARY_TEST_INITIATOR_ID"),
            admin_user_id=_to_int(e, "SECRETARY_ADMIN_USER_ID"),
            require_admin_approval=(e.get("SECRETARY_REQUIRE_ADMIN_APPROVAL") or "").strip().lower()
            == "yes",
            yougile_mode=yougile_mode,
            yougile_pilot_date=pilot_date,
            yougile_artifacts_dir=e.get("SECRETARY_YOUGILE_ARTIFACTS_DIR") or "data/yougile",
            yougile_user_map=e.get("SECRETARY_YOUGILE_USER_MAP") or None,
            yougile_team_base=(
                e.get("SECRETARY_YOUGILE_TEAM_BASE") or e.get("YOUGILE_TEAM_BASE") or ""
            ).strip()
            or None,
            yougile_recurring=(e.get("SECRETARY_YOUGILE_RECURRING") or "").strip().lower()
            == "yes",
            yougile_a_enabled=(e.get("SECRETARY_YOUGILE_A_ENABLED") or "yes").strip().lower()
            != "no",
            yougile_b_enabled=(e.get("SECRETARY_YOUGILE_B_ENABLED") or "yes").strip().lower()
            != "no",
        )

    @property
    def telegram_ready(self) -> bool:
        return bool(
            self.bot_token and self.target_chat_id is not None and self.target_thread_id is not None
        )

    @property
    def llm_wants_real(self) -> bool:
        return self.llm_mode == "real" or (self.llm_mode == "auto" and bool(self.llm_api_key))
