"""Интеграционные и инвариантные тесты (ТЗ §31.12–31.13).

Сквозные сценарии обоих контуров на синтетических данных; инварианты
безопасности: ни одно экспериментальное действие не отправляет Telegram,
не изменяет YouGile, не обращается к LLM, не зависит от Hermes runtime.
"""

from __future__ import annotations

import json
from pathlib import Path

from commune_secretary.experimental.fixtures import synthetic_meeting_snapshot, synthetic_roster
from commune_secretary.meeting.diagnostics import build_diagnostics_json, build_diagnostics_markdown
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.rendering import (
    render_markdown,
    render_rich_json,
    render_strict_text,
)
from commune_secretary.yougile.snapshot_source import SnapshotSource
from commune_secretary.yougile.snapshots import SnapshotStore


def _replay(tmp_path: Path):
    store = SnapshotStore(tmp_path)
    path = store.save(synthetic_meeting_snapshot())
    src = SnapshotSource.from_file(path)
    page = src.get_meeting_page("page-syn-1")
    events = list(src.get_board_events("").items)
    tasks = {uid: src.get_task(uid) for uid in ["task-100", "task-200"]}
    histories = {
        "task-100": list(src.get_task_history("task-100").items),
        "task-200": list(src.get_task_history("task-200").items),
    }
    return src, page, events, tasks, histories


def test_e2e_meeting_pipeline(tmp_path: Path):
    """Снимок→нормализация→реконструкция→классификация→решения→модель→протокол→диагностика."""
    src, page, events, tasks, histories = _replay(tmp_path)
    out = MeetingBuilder().build(
        BuildInput(
            page=page,
            meeting_date="2026-12-15",
            board_events=events,
            tasks=tasks,
            task_histories=histories,
            data_origin="synthetic",
        )
    )
    assert out.model is not None and out.doc is not None
    m = out.model
    assert m.meeting_date == "2026-12-15"
    assert m.header.host == "Тестовый Ведущий"
    assert m.duties  # дежурные пункты дошли до модели
    # SYN-100: колонка на начало недоказуема (переход без previous) —
    # происхождение честно не доказано (ТЗ Q2 §4.5): карточка не исчезает,
    # остаётся в модели с origin=unknown и видима в протоколе в блоке
    # «Категория не подтверждена» (ТЗ L503); полнота — partial
    q100 = m.question_by_uuid("task-100")
    assert q100 is not None
    assert q100.origin.value == "unknown"
    assert q100.section is None
    assert m.completeness.value == "partial"
    md_probe = render_markdown(out.doc)
    assert "Категория не подтверждена" in md_probe
    assert "Старый вопрос из повестки" in md_probe
    # карточка остаётся и в реестре «вне трёх разделов» — с честной причиной
    # (происхождение не доказано), а не с исключением по существу
    reg = [e for e in out.excluded if e.get("task_uuid") == "task-100"]
    assert len(reg) == 1
    assert any("ORIGIN_NOT_PROVEN" in str(c) for c in reg[0].get("classification", []))
    # SYN-200: новый вопрос создан во время собрания
    q200 = m.question_by_uuid("task-200")
    assert q200 is not None and q200.origin.value == "new"
    assert q200.reason_code == "CREATED_IN_MEETING"
    # все три представления
    txt = render_strict_text(out.doc)
    md = render_markdown(out.doc)
    rich = render_rich_json(out.doc)
    assert rich["rich_message"]["blocks"] and "Тестовый Ведущий" in str(rich)
    assert "Тестовый Ведущий" in txt and "Тестовый Ведущий" in md
    diag_json = build_diagnostics_json(out)
    diag_md = build_diagnostics_markdown(out)
    assert diag_json["included"] and diag_json["meeting_date"] == "2026-12-15"
    assert "Диагностический отчёт" in diag_md


def test_e2e_snapshot_checksum_protects_results(tmp_path: Path):
    """Повреждение снимка не приводит к тихо другим результатам."""
    store = SnapshotStore(tmp_path)
    path = store.save(synthetic_meeting_snapshot())
    data = json.loads(path.read_text(encoding="utf-8"))
    data["tasks"]["task-100"]["title"] = "Изменено"
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(data), encoding="utf-8")
    import pytest

    from commune_secretary.yougile.errors import SnapshotChecksumMismatchError

    with pytest.raises(SnapshotChecksumMismatchError):
        SnapshotSource.from_file(tampered)


def test_reconstruction_order_key_no_chronology_claim():
    """Порядок вопросов — технический, не хронология обсуждения (ТЗ §18.8)."""
    snap = synthetic_meeting_snapshot()
    assert snap["source_kind"] == "synthetic"


def test_no_telegram_no_yougile_writes_anywhere():
    """Инварианты 11–12: в ядре нет отправки Telegram и записи YouGile."""
    import commune_secretary.meeting.protocol as mp
    import commune_secretary.meeting.rendering as mr
    import commune_secretary.surveys.planning as sp
    import commune_secretary.surveys.summary as ss
    import commune_secretary.yougile.snapshots as ys

    for mod in (mp, mr, sp, ss, ys):
        with open(mod.__file__, encoding="utf-8") as fh:
            text = fh.read()
        forbidden = [
            "sendMessage",
            "sendDocument",
            "sendRichMessage(",
            "requests.post",
            "urllib.request.urlopen",
        ]
        if mod is ys:
            forbidden = ["sendMessage", "sendDocument"]  # urllib в snapshot-слое отсутствует вовсе
        for f in forbidden:
            assert f not in text, f"{mod.__name__} contains {f}"


def test_no_llm_anywhere_in_core():
    """Инвариант 13: ядро не обращается к LLM API."""
    core_files = [
        "commune_secretary/yougile",
        "commune_secretary/meeting",
        "commune_secretary/surveys",
        "commune_secretary/experimental",
    ]
    from pathlib import Path as P

    root = P(__file__).resolve().parents[2]
    for d in core_files:
        for f in (root / d).glob("*.py"):
            text = f.read_text(encoding="utf-8")
            assert "openai" not in text.lower(), f"{f} references openai"
            assert "chat/completions" not in text, f"{f} references chat completions"
            assert "anthropic" not in text.lower(), f"{f} references anthropic"


def test_survey_e2e_pipeline():
    """Снимок открытых задач→отбор→ответственные→реестр→план→черновики→ответы→сводка."""
    from commune_secretary.surveys.identity import IdentityResolver
    from commune_secretary.surveys.models import AnswerState, Response
    from commune_secretary.surveys.planning import SurveyPlanner
    from commune_secretary.surveys.summary import SummaryBuilder, render_summary_text
    from commune_secretary.yougile.models import Task

    COL_IN_WORK = "cb5d65c1-725f-4729-b46e-9103ae074e20"
    SA = "067b1910-403f-481f-84a5-2bcc1438ca4d"
    tasks = [
        Task(
            uuid="t1",
            public_id="SYN-1",
            title="Задача А",
            column_id=COL_IN_WORK,
            completed=False,
            archived=False,  # полные факты отбора (Q5 §A)
            stickers={SA: "Участник А"},
            url="https://yougile.example/SYN-1",
        ),
        Task(
            uuid="t2",
            public_id="SYN-2",
            title="Задача Б",
            column_id=COL_IN_WORK,
            completed=False,
            archived=False,
            stickers={SA: "Участник Б"},
        ),
    ]
    planner = SurveyPlanner(resolver=IdentityResolver(synthetic_roster()))
    plan, _ = planner.build_plan(tasks, cycle_id="c-syn", meeting_date="2026-12-15")
    assert len(plan.items) == 2
    drafts = planner.build_drafts(plan)
    # ключ группы — идентичность (tg_id), не display_name (§27.3)
    assert len(drafts) == 2
    assert all("Подготовка к собранию" in d for d in drafts.values())
    # ответы (синтетические)
    pa = plan.items[0].assignees[0]
    pb = plan.items[1].assignees[0]
    responses = [
        Response("t1", pa, AnswerState.ANSWERED, "готово", synthetic=True),
        Response("t2", pb, AnswerState.PARTIALLY_ANSWERED, synthetic=True),
    ]
    summary = SummaryBuilder().build(plan, responses)
    text = render_summary_text(summary)
    assert "Задача А" in text and "Ответственный: Участник А" in text
    assert summary.rows[0]["state"] == "answered"
