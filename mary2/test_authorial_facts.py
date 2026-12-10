"""Tests for authorial factual-memory pilot; no network calls."""
import json
import unittest
from direct_script import (authorial_facts_enabled, authorial_prompt_history,
                           build_direct_writer_prompt, build_direct_correction_messages)


class AuthorialFactsTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(_authorial_choices=True, _facts_history_safe=True,
                        interaction_mode="automatico", order=3,
                        relevant_facts="[Embarque] Cabine 4207.",
                        speech_guide="Interpretar Mary: Olá")
        self.history = [
            {"role": "assistant", "content": "HISTORICO_ANTIGO"},
            {"role": "assistant", "content": "ULTIMA_INTERACAO"},
        ]

    def test_prompt_keeps_only_last_and_facts(self):
        prompt = build_direct_writer_prompt(row=self.row, user_text="Prosseguir",
                                            recent_messages=self.history)
        self.assertIn("Cabine 4207", prompt)
        self.assertIn("ULTIMA_INTERACAO", prompt)
        self.assertNotIn("HISTORICO_ANTIGO", prompt)
        self.assertEqual(len(self.history), 2)

    def test_semantic_repair_uses_facts_and_last(self):
        messages = build_direct_correction_messages(
            row=self.row, candidate="[FALA] Mary: Olá", instructions="Contradição factual",
            recent_messages=self.history)
        self.assertIn("Cabine 4207", messages[0]["content"])
        self.assertIn("ULTIMA_INTERACAO", messages[0]["content"])
        self.assertNotIn("HISTORICO_ANTIGO", messages[0]["content"])

    def test_fallback(self):
        for changes in ({"relevant_facts": ""}, {"_facts_history_safe": False},
                        {"interaction_mode": "manual"}, {"_authorial_choices": False}):
            row = dict(self.row, **changes)
            self.assertFalse(authorial_facts_enabled(row))
            self.assertEqual(authorial_prompt_history(row, self.history), self.history)

    def test_first_turn(self):
        self.assertEqual(authorial_prompt_history(self.row, []), [])


if __name__ == "__main__":
    unittest.main()
