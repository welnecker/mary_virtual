"""Tests for authorial factual-memory pilot; no network calls."""
import unittest
from direct_semantic_director import previous_published_segment
from direct_script import (authorial_facts_enabled, authorial_prompt_history,
                           build_direct_writer_prompt, build_direct_correction_messages)


class AuthorialFactsTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(_authorial_choices=True,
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
        for changes in ({"relevant_facts": ""},
                        {"interaction_mode": "manual"}, {"_authorial_choices": False}):
            row = dict(self.row, **changes)
            self.assertFalse(authorial_facts_enabled(row))
            self.assertEqual(authorial_prompt_history(row, self.history), self.history)

    def test_facts_enabled_on_both_routes(self):
        for order, conflict in ((11, False), (12, True), (14, True),
                                (15, False), (19, False), (20, True),
                                (23, False), (36, False)):
            row = dict(self.row, order=order, _conflict_row=conflict,
                       _facts_history_safe=False)
            self.assertTrue(authorial_facts_enabled(row))

    def test_route_filters_last_published(self):
        records = [
            dict(chapter_instance_id="chapter", image_order=11, mary_text="Incidente"),
            dict(chapter_instance_id="chapter", image_order=12, mary_text="Conflito"),
            dict(chapter_instance_id="chapter", image_order=14, mary_text="Despedida hostil"),
            dict(chapter_instance_id="other", image_order=11, mary_text="Outro capítulo"),
        ]
        self.assertEqual(previous_published_segment(records, "chapter", allowed_orders={11}),
                         "Falas:\nIncidente")
        self.assertEqual(previous_published_segment(records, "chapter", allowed_orders={11, 12, 14}),
                         "Falas:\nDespedida hostil")
        self.assertEqual(previous_published_segment(records, "chapter", allowed_orders=set()), "")

    def test_director_context_excludes_accumulated_memory(self):
        from unittest.mock import patch
        from direct_semantic_director import validate_direct_semantic_turn
        row = dict(self.row, relevant_facts="MARCADOR_MEMORIA_ACUMULADA",
                   instant_memory="MARCADOR_LOCAL",
                   speech_guide="Interpretar Mary: MARCADOR_GUIA")
        captured = {}
        def fake_chat(**kwargs):
            captured.update(kwargs)
            return "{}"
        with patch("direct_semantic_director.chat", side_effect=fake_chat):
            validate_direct_semantic_turn(
                api_key="test", model="test", fallback_model="test",
                row=row, interpretation={}, mary_text="Mary: MARCADOR_FALA",
                previous_published="MARCADOR_ANTERIOR")
        payload = captured["messages"][1]["content"]
        self.assertNotIn("MARCADOR_MEMORIA_ACUMULADA", payload)
        self.assertIn("MARCADOR_LOCAL", payload)
        self.assertIn("MARCADOR_ANTERIOR", payload)
        self.assertEqual(payload.count("MARCADOR_GUIA"), 1)
        self.assertEqual(payload.count("MARCADOR_FALA"), 1)
        self.assertNotIn("COMPREENSÃO DA ENTRADA ATUAL", payload)

    def test_first_turn(self):
        self.assertEqual(authorial_prompt_history(self.row, []), [])


if __name__ == "__main__":
    unittest.main()
