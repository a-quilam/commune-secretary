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


def test_check_auth_missing_token_reports_without_secret(capsys, monkeypatch, tmp_path):
    # изоляция от реального файла окружения (ревизия 16.12): на машине
    # владельца ~/.config/horsec/yougile.env существует (синтаксис export),
    # и без изоляции CLI подхватил бы боевой токен и пошёл в сеть
    monkeypatch.setattr(cli, "_YOUGILE_ENV_FILE", tmp_path / "absent.env")
    code = cli.main(["check-auth"], env={})
    out = capsys.readouterr().out
    assert "AUTH_MISSING" in out
    assert code == cli.EXIT_VALIDATION


# ==== Регрессионные тесты по независимой ревизии 16.12.2026 (C-блок) ====


def test_env_file_parses_export_syntax(tmp_path: Path):
    """C3 (ревизия 16.12): `export KEY=VALUE` — боевой формат
    ~/.config/horsec/yougile.env — разбирается; ключ без export не отбрасывается."""
    p = _write_env_file(tmp_path, "export YOUGILE_MCP_TOKEN=tok123\nexport OTHER=y\n")
    assert cli._parse_env_file(p) == {"YOUGILE_MCP_TOKEN": "tok123", "OTHER": "y"}


def test_env_file_parses_quoted_values_and_ignores_bad_keys(tmp_path: Path):
    """C3 (ревизия 16.12): парные кавычки снимаются; ключи не по
    [A-Za-z_][A-Za-z0-9_]* отбрасываются; комментарии игнорируются (§6.2)."""
    p = _write_env_file(
        tmp_path,
        "# ком\n\n"
        'YOUGILE_MCP_TOKEN="tok 123"\n'
        "SINGLE='v a'\n"
        "1BAD=x\n"
        "export 2ALSO_BAD=y\n"
        "BAD-NAME=z\n",
    )
    assert cli._parse_env_file(p) == {
        "YOUGILE_MCP_TOKEN": "tok 123",
        "SINGLE": "v a",
    }


def test_env_file_with_utf8_error_is_noop(tmp_path: Path):
    """C2 (ревизия 16.12): бинарный мусор вместо env-файла — тихий no-op,
    не падение CLI."""
    p = tmp_path / "yougile.env"
    p.write_bytes(b"\xff\xfe\x00binar\x90y\x81junk")
    assert cli._parse_env_file(p) == {}


def test_exception_output_redacts_secrets(tmp_path: Path, capsys, monkeypatch):
    """C1 (ревизия 16.12): при сбое источника секрет из исключения (токен в
    Authorization/Bearer/x-api-key/URL) не попадает в вывод CLI (ТЗ §6.3)."""
    monkeypatch.setattr(cli, "_YOUGILE_ENV_FILE", tmp_path / "absent.env")
    import commune_secretary.experimental.cli as cli_mod

    # пробуем каждый паттерн _SECRET_PATTERNS через _safe_err напрямую
    class Boom(Exception):
        pass

    cases = [
        "Authorization: Bearer sekret-token-value",
        "authorization=sekret-token-value",
        "x-api-key: sekret-token-value",
        "GET https://yougile/api ... Bearer sekret-token-value ... 500",
    ]
    for raw in cases:
        cleaned = cli_mod._safe_err(Boom(raw))
        assert "sekret-token-value" not in cleaned  # C1: секрет удалён
        assert "[REDACTED]" in cleaned  # место секрета помечено
        assert "Boom" in cleaned  # тип исключения сохранён для диагностики


def test_doctor_and_check_auth_redact_token_in_failure(capsys, monkeypatch, tmp_path):
    """C1 end-to-end: check-auth при отказе источника не печатает токен,
    переданный через env-файл."""
    p = _write_env_file(tmp_path, "export YOUGILE_MCP_TOKEN=super-secret-token-123\n")
    monkeypatch.setattr(cli, "_YOUGILE_ENV_FILE", p)
    # ломаем открытие источника: токен «неправильный» → CLI печатает отказ без секрета
    import commune_secretary.experimental.cli as cli_mod

    def broken_open(*a, **kw):
        raise RuntimeError("Authorization: Bearer super-secret-token-123 failed")

    monkeypatch.setattr(cli_mod, "_open_source", broken_open)
    code = cli_mod.main(["check-auth"], env={})
    out = capsys.readouterr().out
    assert "super-secret-token-123" not in out  # C1: секрет не в выводе
    assert "[REDACTED]" in out or "AUTH_FAILED" in out  # отказ помечен
    assert code != cli_mod.EXIT_OK
