"""Загрузка токена из ~/.config/horsec/yougile.env (ТЗ §6.2–6.3).

Файл разбирается как данные (KEY=VALUE), без shell; переменные процесса имеют
приоритет; отсутствующий файл — тихий no-op; секрет не попадает в вывод (§22).
"""

from __future__ import annotations

from pathlib import Path

from commune_secretary.experimental import cli


def _write_env_file(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "yougile.env"
    p.write_text(text, encoding="utf-8")
    return p


def test_env_file_parsed_as_data(tmp_path: Path):
    p = _write_env_file(tmp_path, "# comment\n\nYOUGILE_MCP_TOKEN=tok123\nOTHER=x\n")
    assert cli._parse_env_file(p) == {"YOUGILE_MCP_TOKEN": "tok123", "OTHER": "x"}


def test_env_file_loader_fills_missing_keys(tmp_path: Path, monkeypatch):
    _write_env_file(tmp_path, "YOUGILE_MCP_TOKEN=tok123\n")
    monkeypatch.setattr(cli, "_YOUGILE_ENV_FILE", tmp_path / "yougile.env")
    env: dict = {}
    cli._load_secret_env(env)
    assert env["YOUGILE_MCP_TOKEN"] == "tok123"


def test_process_env_takes_precedence(tmp_path: Path, monkeypatch):
    _write_env_file(tmp_path, "YOUGILE_MCP_TOKEN=from_file\n")
    monkeypatch.setattr(cli, "_YOUGILE_ENV_FILE", tmp_path / "yougile.env")
    env = {"YOUGILE_MCP_TOKEN": "from_process"}
    cli._load_secret_env(env)
    assert env["YOUGILE_MCP_TOKEN"] == "from_process"


def test_missing_env_file_is_silent(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cli, "_YOUGILE_ENV_FILE", tmp_path / "absent.env")
    env: dict = {}
    cli._load_secret_env(env)
    assert env == {}


def test_doctor_reports_presence_not_value(capsys):
    code = cli.main(["doctor"], env={"YOUGILE_MCP_TOKEN": "sekret-tok"})
    out = capsys.readouterr().out
    assert "sekret-tok" not in out
    assert "present" in out
    assert code == cli.EXIT_OK


def test_check_auth_missing_token_reports_without_secret(capsys):
    code = cli.main(["check-auth"], env={})
    out = capsys.readouterr().out
    assert "AUTH_MISSING" in out
    assert code == cli.EXIT_VALIDATION
