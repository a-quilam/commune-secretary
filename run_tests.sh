#!/usr/bin/env bash
# Запуск всех тестов проекта «Распределённый секретарь коммуны».
# Использование: ./run_tests.sh [доп. аргументы pytest]
set -euo pipefail
cd "$(dirname "$0")"

PY=".venv/bin/python"
if [ ! -x "$PY" ]; then
  echo "Нет .venv — создаю виртуальное окружение и ставлю зависимости..."
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi

echo "=== Проверка синтаксиса/импорта ==="
$PY -m compileall -q commune_secretary tests

echo "=== Ruff (стиль и очевидные ошибки) ==="
.venv/bin/ruff check commune_secretary tests || true

echo "=== pytest ==="
.venv/bin/pytest tests "$@"
