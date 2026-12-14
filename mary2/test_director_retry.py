import unittest

from director_retry import channel_review, evidence_review
from openrouter_client import _request_config


class ScopedReviewTest(unittest.TestCase):
    def setUp(self):
        self.parts = dict(action="Olha.", thought="Agora?", speech="Ana: Oi.")
        self.report = dict(acoes_autorais=[dict(id="acao_1", cumprida=True, evidencia="Olha.")],
                           objetivos_guia=[dict(id="fala_1", cumprida=True, evidencia="Oi.")],
                           pensamento_autoral={"ok": True})
        self.result = dict(parsed_response=self.report, objectives_fulfilled=True,
                           scene_completion=dict(authored_action_evaluations=[dict(fulfilled=True)]))

    def review(self, **updates):
        return channel_review((self.parts, self.result), {**self.parts, **updates},
                              ["Olhar"], [{"id": "fala_1"}], {})

    def test_only_changed_channel(self):
        for channel, field, limit in (("action", "acoes_autorais", 700),
                                      ("thought", "pensamento_autoral", 400),
                                      ("speech", "objetivos_guia", 900)):
            with self.subTest(channel=channel):
                check = self.review(**{channel: "Novo"})
                self.assertEqual(check.stage, "DIRECTOR_" + channel.upper())
                self.assertEqual(check.limit, limit)
                self.assertNotIn(field, check.preserved)
                self.assertIn("causalidade_temporal", check.prompt)
                for key in set(self.report) - {field}:
                    self.assertEqual(check.merge({key: None})[key], self.report[key])

    def test_fallback(self):
        self.assertIsNone(self.review(action="A", speech="B"))
        self.result["failed_components"] = ["action", "thought"]
        self.assertIsNone(self.review(action="A"))
        self.result["failed_components"] = []
        self.result["objectives_fulfilled"] = False
        self.assertIsNone(self.review(action="A"))

    def test_scoped_evidence(self):
        check = evidence_review("Identificação ou evidência inválida para acao_1", self.report,
                                ["Olhar"], [], [], "Olha.")
        self.assertEqual(check.limit, 250)
        self.assertNotIn("fala_1", check.prompt)
        for invalid in [[], [dict(id="acao_1", cumprida=True, evidencia="Outra")],
                        [dict(id="acao_2", cumprida=False)]]:
            with self.assertRaises(ValueError):
                check.merge(dict(itens=invalid))
        merged = check.merge(dict(itens=[dict(id="acao_1", cumprida=False)]))
        self.assertFalse(merged["acoes_autorais"][0]["cumprida"])
        self.assertTrue(self.report["acoes_autorais"][0]["cumprida"])
        self.assertIsNone(evidence_review("JSON inválido", self.report, [], [], [], ""))

    def test_speech_evidence_is_positional(self):
        check = evidence_review("Evidência inválida para fala_1: copie literalmente a fala pareada, sem paráfrase.",
                                self.report, [], [dict(direction="Saúde")], [dict(text="Oi.")], "")
        self.assertNotIn("Olha.", check.prompt)
        self.assertEqual(check.merge({"itens": self.report["objetivos_guia"]}), self.report)

    def test_limits(self):
        model = "deepseek/deepseek-v4.1-flash-1017"
        for recovery in (False, True):
            for stage, size in (("ACTION", 700), ("THOUGHT", 400), ("SPEECH", 900), ("EVIDENCE", 250)):
                cfg = _request_config(model, "DIRECTOR_" + stage, size, recovery=recovery)
                self.assertEqual(cfg["max_tokens"], size)
        self.assertEqual(_request_config(model, "SEMANTIC_DIRECTOR", 2600, recovery=False)["max_tokens"], 2600)
