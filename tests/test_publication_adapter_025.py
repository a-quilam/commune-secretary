import unittest

from commune_secretary.publication_adapter import SourceRecord, question_blocks, validate_digest


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.src = [
            SourceRecord("a", "Решение: выделить 15 000 ₽", "explicit_record", "unknown"),
            SourceRecord("b", "Предлагается 20 000 ₽", "tentative", "current"),
        ]

    def result(
        self,
        kind="recorded_decision",
        quote="выделить 15 000 ₽",
        record="a",
        summary="Выделить 15 000 ₽.",
    ):
        return {"summary": summary, "claims": [{"record_id": record, "quote": quote, "kind": kind}]}

    def test_supported(self):
        self.assertTrue(validate_digest(self.result(), self.src))

    def test_not_confirmed(self):
        self.assertFalse(validate_digest(self.result(kind="current_decision"), self.src))

    def test_invented_quote(self):
        self.assertFalse(validate_digest(self.result(quote="выделить 20 000 ₽"), self.src))

    def test_invented_number(self):
        self.assertFalse(validate_digest(self.result(summary="Выделить 99 000 ₽."), self.src))

    def test_proposal_not_decision(self):
        self.assertFalse(
            validate_digest(
                self.result(record="b", quote="Предлагается 20 000 ₽", summary="20 000 ₽"), self.src
            )
        )

    def test_details(self):
        b = question_blocks(
            title_node={"type": "bold", "text": "Цветы"},
            summary="Выделить 15 000 ₽.",
            decision="Выделить 15 000 ₽.",
            status="Обсуждено",
            source_texts=["исходная запись"],
        )
        self.assertEqual(len(b), 4)
        self.assertEqual(b[-1]["type"], "details")
        self.assertEqual(b[-1]["blocks"][0]["text"], "исходная запись")

    def test_long_source_not_cut(self):
        s = "а" * 40000
        b = question_blocks(title_node="Название", summary="Кратко", source_texts=[s])
        self.assertEqual(b[-1]["blocks"][0]["text"], s)
