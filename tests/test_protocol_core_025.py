import unittest
from datetime import time

from commune_secretary.protocol_core import (
    EVENT_ALIASES,
    annotated_clock,
    canonical_task_uuid,
    changed_records,
    evidence_view,
    infer_start_column,
    origin_from_column,
    records,
)


class ProtocolTests(unittest.TestCase):
    def test_clock_with_note(self):
        x = annotated_clock("02:35 и ремонт")
        self.assertEqual((x.value, x.note, x.issue), (time(2, 35), "и ремонт", None))

    def test_clock_dots(self):
        self.assertEqual(annotated_clock("2.35").value, time(2, 35))

    def test_clock_invalid(self):
        self.assertEqual(annotated_clock("29:75").issue, "invalid")

    def test_clock_two_times(self):
        self.assertEqual(annotated_clock("02:35 или 03:00").issue, "ambiguous")

    def test_empty_clock(self):
        self.assertEqual(annotated_clock(None).issue, "missing")

    def test_bad_clock(self):
        self.assertIsNone(annotated_clock("02:350").value)

    def test_html_explicit(self):
        r = records("<p><strong>Решение:</strong> выделить <strong>15 000 ₽</strong>.</p>")
        self.assertEqual(
            [(x.kind, x.text) for x in r], [("explicit_record", "Решение: выделить 15 000 ₽.")]
        )

    def test_implicit_records(self):
        for s in ["Возмещаем", "Не запостим", "Приняли бюджет 5–7к", "Вешаем"]:
            with self.subTest(s=s):
                self.assertEqual(records(s)[0].kind, "action_candidate")

    def test_explicit_variants(self):
        for s in ["Итог: проверяем", "Согласованный бюджет: 935 ₽", "Решение собрания: вешаем"]:
            self.assertEqual(records(s)[0].kind, "explicit_record")

    def test_hedged(self):
        self.assertEqual(records("upd: вроде бы 15к приняли")[0].kind, "tentative")

    def test_no_decision(self):
        self.assertEqual(
            records("Решение по способу монтажа пока не принято.")[0].kind, "tentative"
        )

    def test_keep_context(self):
        self.assertEqual(
            evidence_view("Яйцо с энергетиками. Ищем крышку")["records"][0]["text"],
            "Яйцо с энергетиками. Ищем крышку",
        )

    def test_empty(self):
        self.assertTrue(evidence_view("<p> </p>")["empty"])

    def test_old_dated(self):
        self.assertTrue(records("<p><strong>24.11</strong> договорились</p>")[0].dated)

    def test_script_not_text(self):
        self.assertEqual(records("<p>Итог: да</p><script>foo()</script>")[0].text, "Итог: да")
        self.assertEqual(len(records("<p>Итог: да</p><script>foo()</script>")), 1)

    def test_diff(self):
        self.assertEqual(
            [
                x.text
                for x in changed_records(
                    "<p>Вопрос</p>", "<p>Вопрос</p><p>Возмещаем</p>", before_known=True
                )
            ],
            ["Возмещаем"],
        )

    def test_diff_unknown(self):
        self.assertEqual(changed_records(None, "Решение: да", before_known=False), [])

    def test_message_card(self):
        u = "00000000-0000-4000-8000-000000000001"
        self.assertEqual(
            canonical_task_uuid(
                {
                    "taskId": "RNDM-74",
                    "changeType": "message",
                    "changedObjectId": u + ":123",
                    "objectId": u,
                    "content": {"rawEvent": {"obj": u}},
                }
            ),
            u,
        )

    def test_non_task(self):
        self.assertIsNone(canonical_task_uuid({"objectId": "00000000-0000-4000-8000-000000000001"}))

    def test_conflicting_uuid(self):
        self.assertIsNone(
            canonical_task_uuid(
                {
                    "taskId": "RNDM-1",
                    "changeType": "move",
                    "objectId": "00000000-0000-4000-8000-000000000001",
                    "changedObjectId": "00000000-0000-4000-8000-000000000002",
                }
            )
        )

    def test_restore(self):
        self.assertEqual(EVENT_ALIASES["restore"], "task_restored")

    def test_chain(self):
        self.assertEqual(
            infer_start_column(
                [{"from": "Новые вопросы", "to": "Ждут"}, {"from": "Ждут", "to": "Обсуждено"}]
            ),
            ("Новые вопросы", "first_move"),
        )

    def test_chain_conflict(self):
        self.assertEqual(
            infer_start_column([{"from": "A", "to": "B"}, {"from": "C", "to": "D"}]),
            (None, "conflict"),
        )

    def test_origins(self):
        self.assertEqual(origin_from_column("Новые вопросы"), "new")
        self.assertEqual(origin_from_column("Ждут"), "old")
        self.assertEqual(origin_from_column("Перенос"), "carried")
        self.assertEqual(origin_from_column("Новые вопросы", prior_transfer=True), "carried")
        self.assertEqual(origin_from_column(None), "unknown")
