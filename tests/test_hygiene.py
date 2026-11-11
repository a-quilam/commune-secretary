"""Группа H: гигиена проекта (без сети и реального времени).

- все модули пакета импортируются и компилируются (синтаксис);
- ruff чист (если установлен в окружении);
- нет прямых datetime.now() вне разрешённых мест (storage.utcnow_iso/SystemClock);
- в тестах нет снов на реальное время (time.sleep / asyncio.sleep != 0);
- в git-дереве нет секретов (форматы токенов) и запрещённых файлов (.env, *.db).
"""

from __future__ import annotations

import importlib
import pathlib
import pkgutil
import re
import shutil
import subprocess

import pytest

import commune_secretary

ROOT = pathlib.Path(commune_secretary.__file__).parent
PROJECT = ROOT.parent

# datetime.now() разрешён только как источник времени: utcnow_iso и SystemClock
ALLOWED_NOW_FILES = {"storage.py", "clock.py"}

SECRET_PATTERNS = [
    # Telegram bot token: <8-10 цифр>:<30+ символы алфавита base64-подобного>
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"),
    # OpenAI-подобный ключ
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    # присвоение длинного литерала «секретной» переменной
    re.compile(r"(?i)\b(api_key|token|password|secret)\s*=\s*['\"][A-Za-z0-9/+_-]{24,}['\"]"),
]
FORBIDDEN_TRACKED_SUFFIXES = (".env", ".db", ".sqlite", ".sqlite3", ".pem", ".key")
FORBIDDEN_TRACKED_NAMES = {".env", "secretary.db"}


def package_modules() -> list[str]:
    return [
        m.name
        for m in pkgutil.walk_packages(commune_secretary.__path__, prefix="commune_secretary.")
    ]


def test_all_modules_importable() -> None:
    names = package_modules()
    assert len(names) >= 15, f"модулей подозрительно мало: {names}"
    for name in names:
        assert importlib.import_module(name) is not None, name


def test_all_sources_compile() -> None:
    checked = 0
    for path in sorted(ROOT.rglob("*.py")):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")
        checked += 1
    assert checked >= 20, f"исходников подозрительно мало: {checked}"


def test_ruff_clean() -> None:
    ruff = shutil.which("ruff", path=str(PROJECT / ".venv" / "bin")) or shutil.which("ruff")
    if ruff is None:
        pytest.skip("ruff недоступен в окружении")
    result = subprocess.run(
        [ruff, "check", "."],
        cwd=PROJECT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"ruff нашёл нарушения:\n{result.stdout}\n{result.stderr}"


def test_no_direct_datetime_now_outside_clock_sources() -> None:
    offenders = []
    for path in sorted(ROOT.rglob("*.py")):
        if path.name in ALLOWED_NOW_FILES:
            continue
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "datetime.now(" in line:
                offenders.append(f"{path.relative_to(PROJECT)}:{i}: {line.strip()}")
    assert not offenders, "время только через Clock/storage.utcnow_iso:\n" + "\n".join(offenders)


def test_no_real_sleeps_in_tests() -> None:
    offenders = []
    tests_dir = PROJECT / "tests"
    for path in sorted(tests_dir.rglob("*.py")):
        if path.name == "test_hygiene.py":
            continue  # этот файл содержит текст проверок, а не реальные сны
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            s = line.strip()
            if s.startswith("#"):
                continue
            if "time.sleep(" in s:
                offenders.append(f"{path.name}:{i}: {s}")
            if "asyncio.sleep(" in s and "asyncio.sleep(0)" not in s:
                offenders.append(f"{path.name}:{i}: {s}")
    assert not offenders, "тесты не должны ждать реального времени:\n" + "\n".join(offenders)


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=PROJECT, capture_output=True, text=True, check=True
    )
    return [f for f in out.stdout.splitlines() if f]


def test_no_forbidden_files_tracked() -> None:
    bad = [
        f
        for f in _tracked_files()
        if f.endswith(FORBIDDEN_TRACKED_SUFFIXES)
        or pathlib.PurePosixPath(f).name in FORBIDDEN_TRACKED_NAMES
    ]
    assert not bad, f"в git не должно быть секретов/баз: {bad}"


def test_env_example_has_empty_secrets() -> None:
    env_example = PROJECT / ".env.example"
    assert env_example.exists(), ".env.example должен существовать"
    for line in env_example.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if re.match(r"(?i)^SECRETARY_(BOT_TOKEN|LLM_API_KEY)\s*=", s):
            value = s.split("=", 1)[1].strip()
            assert value == "", f"в .env.example не должно быть реального секрета: {s[:40]}"
    # live-предохранитель задокументирован
    assert "SECRETARY_LIVE" in env_example.read_text(encoding="utf-8")


def test_no_secrets_in_tracked_files() -> None:
    bad = []
    for f in _tracked_files():
        path = PROJECT / f
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for pat in SECRET_PATTERNS:
            m = pat.search(text)
            if m:
                bad.append(f"{f}: {m.group(0)[:12]}…")
    assert not bad, "похоже на секреты в git:\n" + "\n".join(bad)


def test_documentation_files_present() -> None:
    for name in ("README.md", "AGENTS.md", ".env.example", "pyproject.toml", "run_tests.sh"):
        assert (PROJECT / name).exists(), f"нет {name}"
    assert list((PROJECT / "systemd").glob("*.service")), "нет systemd-юнита"
