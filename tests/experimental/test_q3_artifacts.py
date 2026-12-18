"""ТЗ Q3 §D: артефакты реконструкции — quality.json, candidates.tsv, comparison.md,
права 0600/0700 с момента создания. Только синтетика, без сети.
"""

from __future__ import annotations

import json
import os

import pytest

from commune_secretary.experimental import cli

ARTIFACTS = (
    "meeting_model.json",
    "protocol.md",
    "protocol.txt",
    "rich_payload.json",
    "diagnostics.json",
    "diagnostics.md",
    "candidates.tsv",
    "comparison.md",
    "quality.json",
)


def _run(out, tmp_path):
    code = cli.main(["reconstruct-meeting", "--synthetic", "--out", str(out)])
    assert code in (cli.EXIT_OK, cli.EXIT_SOURCE_ERROR)  # синтетика — partial, но draft пишется
    return out


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission modes")
def test_artifacts_written_with_secure_modes(tmp_path):
    out = tmp_path / "art"
    _run(out, tmp_path)
    for name in ARTIFACTS:
        p = out / name
        assert p.is_file(), name
        assert oct(os.stat(p).st_mode & 0o777) == "0o600", name  # 0600 с момента создания
    assert oct(os.stat(out).st_mode & 0o777) == "0o700"  # закрытый каталог


def test_quality_json_fields(tmp_path):
    out = _run(tmp_path / "art", tmp_path)
    q = json.loads((out / "quality.json").read_text(encoding="utf-8"))
    for key in (
        "source_complete",
        "reconstruction_completeness",
        "historical_header_version",
        "boundaries_verified",
        "candidates",
        "decisions_by_class",
        "link_coverage",
        "rich_status",
    ):
        assert key in q, key
    cand = q["candidates"]
    assert set(cand) == {"membership", "origin", "disposition"}
    lc = q["link_coverage"]
    assert set(lc) == {"checked", "linked", "unavailable", "reasons"}
    assert lc["checked"] == lc["linked"] + lc["unavailable"]
    assert q["rich_status"] in ("ok", "limit_exceeded")


def test_candidates_tsv_has_axes_columns(tmp_path):
    out = _run(tmp_path / "art", tmp_path)
    lines = (out / "candidates.tsv").read_text(encoding="utf-8").strip().split("\n")
    header = lines[0].split("\t")
    assert header[:8] == [
        "task_uuid",
        "public_id",
        "title",
        "membership",
        "origin",
        "disposition",
        "section",
        "reason_code",
    ]
    assert len(lines) >= 2  # синтетическая фикстура содержит кандидатов


def test_comparison_md_representations_equal(tmp_path):
    out = _run(tmp_path / "art", tmp_path)
    cmp_md = (out / "comparison.md").read_text(encoding="utf-8")
    assert "Представления: protocol.txt" in cmp_md
    rep = cli._comparison_report(
        _rebuild_out(out)
    )  # прямой отчёт: элементы трёх представлений совпадают
    assert rep["identical"] is True, rep["issues"]
    assert "нет" in cmp_md.split("## Расхождения")[1]


def _rebuild_out(out_dir):
    """Восстановить BuildOutput из сохранённого meeting_model.json не требуется:
    сравнение выполняется на модели; для теста повторно строим из фикстуры."""
    from commune_secretary.experimental.fixtures import synthetic_meeting_snapshot
    from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
    from commune_secretary.yougile.snapshot_source import SnapshotSource
    from commune_secretary.yougile.snapshots import SnapshotStore

    store = SnapshotStore(out_dir.parent / "snaps2")
    path = store.save(synthetic_meeting_snapshot())
    src = SnapshotSource.from_file(path)
    page = src.get_meeting_page(src._page.page_uuid) if src._page is not None else None
    events = src.get_board_events("").items
    tasks = {uid: src.get_task(uid) for uid in (src.snapshot.get("tasks") or {})}
    histories = {
        uid: src.get_task_history(uid).items for uid in (src.snapshot.get("task_histories") or {})
    }
    date = src.meeting_date
    return MeetingBuilder().build(
        BuildInput(
            page=page,
            meeting_date=date,
            board_events=events,
            tasks=tasks,
            task_histories=histories,
            data_origin="reconstructed_fixture",
        )
    )


def test_secure_write_atomic_0600(tmp_path):
    p = tmp_path / "f.txt"
    cli._write(p, "data")
    assert p.read_text(encoding="utf-8") == "data"
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"
    # перезапись не оставляет временных файлов
    cli._write(p, "data2")
    assert p.read_text(encoding="utf-8") == "data2"
    assert [x.name for x in tmp_path.iterdir()] == ["f.txt"]


def test_secure_outdir_real_data_rejects_wide_dir(tmp_path, capsys):
    wide = tmp_path / "wide"
    wide.mkdir()
    os.chmod(wide, 0o755)
    code = cli._secure_outdir(wide, real_data=True)
    assert code == cli.EXIT_VALIDATION
    assert "VALIDATION_ERROR" in capsys.readouterr().out


def test_secure_outdir_synthetic_tightens_dir(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    os.chmod(d, 0o755)
    assert cli._secure_outdir(d, real_data=False) is None
    assert oct(os.stat(d).st_mode & 0o777) == "0o700"
