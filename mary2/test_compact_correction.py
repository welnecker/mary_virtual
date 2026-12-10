"""Regression checks for compact staged repairs."""
import json
import unittest
from direct_script import build_direct_correction_messages


class CompactCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(interaction_mode="auto", speech_guide="Interpretar Mary: pergunta\nInterpretar Silvia: responde\nInterpretar Mary: agradece",
                        action_guide="Abre o cardápio", thought_guide="Sem pensamento",
                        permanent_memory="Fato global", physical_memory="Fato físico",
                        initial_description="Contexto da cena", instant_memory="Mesa do restaurante",
                        revelation_policy="Não revelar segredo", negative_prompt="Não sair da mesa")
        self.history = [{"role": "user", "content": "Fato antigo"},
                        {"role": "assistant", "content": "Resposta antiga"},
                        {"role": "user", "content": "Última pergunta"},
                        {"role": "assistant", "content": "Última resposta"}]

    def build(self, instructions, **kwargs):
        messages = build_direct_correction_messages(
            row=self.row, candidate="[FALA] Mary: Olá", instructions=instructions,
            recent_messages=self.history, user_text="Prosseguir", **kwargs)
        payload = json.loads(messages[0]["content"].split("CONTEXTO CORRETIVO\n", 1)[1])
        return messages, payload

    def test_structural_keeps_guides_and_last_exchange(self):
        messages, data = self.build("Participações ausentes: Mary")
        self.assertEqual(data["conversa_publicada"], self.history[-2:])
        self.assertEqual(data["linha_autoral"]["SEQUÊNCIA VERBAL AUTORAL"], ["Mary", "Silvia", "Mary"])
        self.assertEqual(data["linha_autoral"]["REVELAÇÃO"], self.row["revelation_policy"])
        self.assertEqual(data["linha_autoral"]["PROMPT NEGATIVO"], self.row["negative_prompt"])
        self.assertEqual(data["linha_autoral"]["MEMÓRIA PERMANENTE-GLOBAL"], self.row["permanent_memory"])
        self.assertEqual(data["fala_atual_usuario"], "")
        self.assertEqual(messages[1]["content"], "[FALA] Mary: Olá")

    def test_semantic_keeps_full_history(self):
        _, data = self.build("Contradição factual")
        self.assertEqual(data["conversa_publicada"], self.history)

    def test_telegram_contract(self):
        messages, _ = self.build("Participações ausentes: Mary", telegram=True)
        self.assertIn("Canal Telegram", messages[0]["content"])


if __name__ == "__main__":
    unittest.main()
