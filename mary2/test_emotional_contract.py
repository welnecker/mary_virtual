import json
import unittest

from emotional_contract import assessment_messages, normalize_assessment, conflict_snapshot
from direct_script import resolve_hurt_loop_row


class EmotionalContractTests(unittest.TestCase):
    def test_suggestion_requires_real_evidence(self):
        raw = json.dumps({"violation": True, "reason": "Suposta imposição",
                          "violation_evidence": "Você tem obrigação"})
        result = normalize_assessment(raw, "Imaginei uma tatuagem no seio.")
        self.assertFalse(result["violation"])

    def test_real_insult_with_literal_evidence(self):
        raw = json.dumps({"violation": True, "reason": "Insulto",
                          "violation_evidence": "Você é ridícula"})
        self.assertTrue(normalize_assessment(raw, "Você é ridícula")["violation"])

    def test_repair_and_new_offense_cannot_coexist(self):
        raw = json.dumps({"violation": True, "reason": "Insulto",
                          "violation_evidence": "ridícula", "forgiven": True,
                          "repair_evidence": "Desculpe"})
        self.assertFalse(normalize_assessment(raw, "Desculpe, ridícula")["forgiven"])

    def test_short_literal_repair(self):
        self.assertTrue(normalize_assessment(
            '{"forgiven": true, "repair_evidence": "Ok"}', "Ok")["forgiven"])

    def test_origin_is_frozen_and_history_is_available(self):
        row = {"speech_guide": "Mary aprecia o desenho",
               "user_suggestion": "Mostre o desenho", "negative_prompt": "Não pressionar"}
        snap = conflict_snapshot(row, {"reason": "Pressão após negativa",
                                      "violation_evidence": "Você tem que fazer"})
        snap["active"] = True
        history = [{"role": "assistant", "content": "Não quero fazer agora."}]
        payload = json.loads(assessment_messages({"speech_guide": "Nova cena"}, {},
                           snap, history, "Tudo bem", "Janio")[1]["content"])
        self.assertEqual(payload["linha_de_origem"]["speech_guide"], row["speech_guide"])
        self.assertEqual(payload["motivo_original"], "Pressão após negativa")
        self.assertEqual(payload["historico_cronologico"], history)
        loop = resolve_hurt_loop_row({"speech_guide": "LIMITE_INTERACOES=3"},
                                    {"conflict_reason": snap["conflict_reason"]}, 0, 3)
        self.assertIn("Pressão após negativa", loop["speech_guide"])
        self.assertTrue(loop["emotional_loop_active"])


if __name__ == "__main__":
    unittest.main()
