"""Structural freedom within a single authored turn, independent of model/provider."""
import unittest
from unittest.mock import patch

import direct_semantic_director as director
from direct_script import authored_dialogue_moves
from output_filter import parse_mary_components, render_mary_segments


def row(*names):
    return {"_authorial_choices": True, "interaction_mode": "automatico",
            "speech_guide": "<br>".join(f"Interpretar {name} : Improvisar." for name in names)}


def prepare(script, speech):
    result = director.normalize_authorial_speech(script, speech)
    return director.trim_authorial_speech_tail(script, result)


class Continuations(unittest.TestCase):
    def test_fragmented_guide_six(self):
        names = ["Donisete", "Mary"] * 5
        script = row(*names)
        for count in (1, 3, 6, 12):
            lines = [f"{name}: Texto {i}." for i, name in enumerate(names)]
            lines[5] = "\n".join(f"Mary: Parte {i}." for i in range(count))
            speech = prepare(script, "\n".join(lines))
            moves = director._spoken_moves(speech)
            self.assertEqual(director._spoken_sequence(speech), names)
            self.assertEqual(moves[5]["text"], "Mary: " + "\n".join(
                f"Parte {i}." for i in range(count)))
            self.assertEqual(prepare(script, speech), speech)

    def test_multiple_speakers_and_final_tail(self):
        speech = "Ana Maria: Oi!\nANA   MARIA : Tudo bem?\nJoão: Sim.\nJoão: E você?"
        self.assertEqual(prepare(row("Ana Maria", "João"), speech),
                         "Ana Maria: Oi!\nTudo bem?\nJoão: Sim.\nE você?")

    def test_one_person_and_decorated_labels(self):
        speech = "**Débora:** Um...\n\n— **DÉBORA** : dois...\nDébora: **três!**"
        self.assertEqual(prepare(row("Débora"), speech),
                         "**Débora:** Um...\n\ndois...\n**três!**")

    def test_explicit_repetitions(self):
        speech = "A: Primeira\nA: Segunda\nB: Terceira\nB: Quarta"
        self.assertEqual(prepare(row("A", "A", "B", "B"), speech), speech)
        self.assertEqual(prepare(row("A", "A", "B"), speech),
                         "A: Primeira\nA: Segunda\nB: Terceira\nQuarta")

    def test_manual_and_telegram_are_unchanged(self):
        text = "A: Teste\nA: Continuação"
        for change in ({"interaction_mode": "bloqueado"}, {"interaction_mode": "dinamico"},
                       {"interaction_mode": ""}, {"_authorial_choices": False},
                       {"speech_guide": "Interpretar: falar livremente."}):
            self.assertEqual(prepare({**row("A"), **change}, text), text)

    def test_ambiguous_or_invalid_orders_fail_locally(self):
        cases = [(row("A","A"), "A: Um\nA: Dois\nA: Três"),
                 (row("A","A","B"), "A: Um\nB: Dois"),
                 (row("A","B"), "B: Um\nA: Dois"),
                 (row("A","B"), "A: Um\nC: Extra\nB: Dois"),
                 (row("A","B"), "A: Um\nB: Dois\nC: Extra")]
        for script, speech in cases:
            self.assertEqual(prepare(script, speech), speech)
            with patch.object(director, "chat", side_effect=AssertionError):
                result = director.validate_direct_semantic_turn(
                    api_key="", model="", fallback_model=None, row=script,
                    interpretation={}, mary_text=speech)
            self.assertTrue(result["local"])
            self.assertFalse(result["fulfilled"])

    def test_continuations_and_channels(self):
        result = prepare(row("Mary"), "Mary: Olá!\nTudo bem?\nMary: §rsrsrs...§")
        raw = render_mary_segments([("action", "Ela sorri."), ("thought", "Agora!"),
                                    ("speech", result)])
        self.assertEqual(parse_mary_components(raw), {
            "action": "Ela sorri.", "thought": "Agora!", "speech": "Mary: Olá!\nTudo bem?\nrsrsrs..."})

    def test_evidence_is_bound_to_the_turn(self):
        script = row("Mary","Silvia")
        speech = prepare(script, "Mary: Um.\nMary: Dois.\nSilvia: Três.")
        expected = authored_dialogue_moves(script["speech_guide"])
        reports = [{"id": "fala_1", "cumprida": True, "evidencia": "Dois."},
                   {"id": "fala_2", "cumprida": True, "evidencia": "Três."}]
        actual = director._spoken_moves(speech)
        self.assertFalse(director._check_positional_moves(expected, actual, reports)[1])
        reports[0]["evidencia"] = "Três."
        self.assertTrue(director._check_positional_moves(expected, actual, reports)[1])

    def test_writer_receives_memory_and_allows_paragraphs(self):
        from direct_script import build_direct_writer_prompt
        script = dict(row("Ana"), physical_memory="Olhos verdes.")
        prompt = build_direct_writer_prompt(row=script, all_rows=[script],
                                            recent_messages=[], user_text="Prosseguir", speech_only=True)
        self.assertIn("Olhos verdes.", prompt)
        self.assertIn("parágrafos", prompt)

    def test_only_formatting_does_not_bypass_semantic_review(self):
        script = row("Ana", "Bia")
        speech = prepare(script, "Ana: Um.\nAna: Dois.\nBia: Três.")
        with patch.object(director, "chat", side_effect=RuntimeError("director invoked")) as chat:
            try:
                director.validate_direct_semantic_turn(
                    api_key="mock", model="mock", fallback_model=None, row=script,
                    interpretation={}, mary_text=speech)
            except RuntimeError as exc:
                self.assertEqual(str(exc), "director invoked")
            chat.assert_called()
