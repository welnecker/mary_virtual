import json
import unittest
from unittest.mock import patch

import direct_semantic_director as director
from director_retry import Review, ordered_speech_fragments


class SpeechEvidence(unittest.TestCase):
    def test_ordered_quotes(self):
        for separator in ("...", "…", "[...]", "[…]"):
            self.assertTrue(ordered_speech_fragments(
                separator.join(["um", "dois", "três"]), "um!\nE dois... Agora três."))

    def test_invalid_quotes(self):
        for quote in ("dois...um", "um...um", "um...quatro", "um...doi",
                      "um... ", "...", "um...!...dois", None):
            with self.subTest(quote=quote):
                self.assertFalse(ordered_speech_fragments(quote, "um e dois"))

    def test_cannot_borrow_from_another_turn(self):
        moves = director.authored_dialogue_moves("Interpretar Ana: A.<br>Interpretar Ana: B.")
        actual = [{"text": "um e dois"}, {"text": "três"}]
        reports = [dict(id="fala_1", cumprida=True, evidencia="um...três"),
                   dict(id="fala_2", cumprida=True, evidencia="três")]
        self.assertTrue(director._check_positional_moves(moves, actual, reports)[1])
        reports[0]["evidencia"] = "um...dois"
        self.assertFalse(director._check_positional_moves(moves, actual, reports)[1])

    def test_action_repair_still_requires_contiguous_evidence(self):
        review = Review("DIRECTOR_EVIDENCE", 200, "", {"acoes_autorais": [{}]},
                        {"acao_1": ("acoes_autorais", 0, "Abre a janela e sorri.")})
        with self.assertRaises(ValueError):
            review.merge({"itens": [dict(id="acao_1", cumprida=True, evidencia="Abre...sorri")]})

    def test_rejected_repair_keeps_report_and_blocks_approval(self):
        report = {"objetivos_guia": [dict(id="fala_1", cumprida=True, evidencia="Outra")],
                  "causalidade_temporal": {"speech": {"ok": True}}}
        for raw in ("{", "{}", json.dumps({"itens": [
                dict(id="fala_1", cumprida=True, evidencia="Um...inventado")]})):
            with patch.object(director, "chat", return_value=raw):
                result = director.validate_direct_semantic_turn(
                    api_key="test", model="mock", fallback_model=None,
                    row=dict(_authorial_choices=True, interaction_mode="automatico",
                             speech_guide="Interpretar Ana: Contar."),
                    interpretation={}, mary_text="Ana: Um e dois.",
                    ordered_narrative="[FALA]\nAna: Um e dois.",
                    technical_report=report, technical_feedback="Evidência inválida para fala_1")
            self.assertFalse(result["fulfilled"])
            self.assertEqual(result["parsed_response"], report)
            self.assertIn("fala_1", result["technical_issue"])
            self.assertNotIn("causalidade_temporal", result["technical_issue"])
