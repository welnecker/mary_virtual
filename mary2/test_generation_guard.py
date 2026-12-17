import json
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import Mock, patch

from direct_semantic_director import validate_direct_semantic_turn
from generation_guard import validate_and_repair
from openrouter_client import OpenRouterError, chat
from output_filter import parse_mary_components
from token_usage import account_request, budget_status, interaction_budget


class StagedValidationTests(TestCase):
    def setUp(self):
        self.audit = Mock()
        self.original = "[AÇÃO]\nMary pega o copo.\n[FALA]\nMary: Um brinde!\nSilvia: Aos cinco dias!\n[PENSAMENTO]\nFinalmente."

    def run_guard(self, validate, correct, raw=None):
        return validate_and_repair(
            self.original if raw is None else raw, validate=validate,
            correct=correct, audit=self.audit,
        )

    def test_initial_approval_requires_one_evaluation(self):
        validate = Mock(return_value={"fulfilled": True})
        correct = Mock()
        result, _ = self.run_guard(validate, correct)
        self.assertEqual(result, self.original)
        validate.assert_called_once()
        correct.assert_not_called()

    def test_internal_turn_marker_never_reaches_director(self):
        for invalid in ("#turno do usuário: Prosseguir", "[FALA]\nProsseguir"):
            with self.subTest(invalid=invalid):
                validate = Mock(return_value={"fulfilled": True})
                self.run_guard(validate, Mock(return_value=self.original), raw=invalid)
                validate.assert_called_once()
                self.assertEqual(validate.call_args.args[1], parse_mary_components(self.original)["speech"])

    def test_repairs_only_selected_components_literally(self):
        for targets, patch_text in (
            (["action"], "[AÇÃO]\nMary ergue o copo.\n[FALA]\nSilvia: Texto trocado."),
            (["thought"], "[PENSAMENTO]\nQue bom estar aqui.\n[AÇÃO]\nMary sai."),
            (["thought", "action"], "[AÇÃO]\nMary ergue o copo.\n[PENSAMENTO]\nQue bom estar aqui."),
        ):
            with self.subTest(targets=targets):
                director = Mock(side_effect=[
                    {"fulfilled": False, "failed_components": targets},
                    {"fulfilled": True},
                ])
                correct = Mock(return_value=patch_text)
                result, _ = self.run_guard(director, correct)
                original = parse_mary_components(self.original)
                revised = parse_mary_components(result)
                for channel in original.keys() - set(targets):
                    self.assertEqual(revised[channel], original[channel])
                correct.assert_called_once()
                self.assertEqual(director.call_count, 2)

    @patch("direct_semantic_director.chat")
    def test_physical_repair_with_real_director_contract(self, director):
        row = {
            "action_guide": "Mary ergue o copo.",
            "speech_guide": "Interpretar Mary: Um brinde!\nInterpretar Silvia: Aos cinco dias!",
        }
        reports = {
            "coerencia_conversacional": {"ok": True},
            "naturalidade": {"ok": True},
            "contradicao_dura": {"existe": False},
            "violacao_revelacao": {"existe": False},
            "objetivos_guia": [{
                "alcancado": True, "objetivo": "Propor um brinde", "evidencia": "Um brinde!",
            }],
        }
        director.side_effect = [
            json.dumps({
                **reports, "cena_atual": {"cumprida": False},
                "acoes_autorais": [{"id": "acao_1", "cumprida": False}],
            }),
            json.dumps({
                **{key: value for key, value in reports.items() if key != "objetivos_guia"},
                "cena_atual": {"cumprida": True},
                "acoes_autorais": [{
                    "id": "acao_1", "cumprida": True, "evidencia": "Mary ergue o copo.",
                }],
            }),
        ]

        def validate(parts, speech, **options):
            return validate_direct_semantic_turn(
                api_key="test", model="test", fallback_model=None, row=row,
                interpretation={}, mary_text=speech, mary_action=parts["action"],
                mary_thought=parts["thought"], **options,
            )

        correct = Mock(return_value="[AÇÃO] Mary ergue o copo.\n[FALA] Silvia: Texto trocado.")
        result, final = self.run_guard(validate, correct)
        self.assertTrue(final["fulfilled"])
        self.assertEqual(parse_mary_components(result)["speech"], parse_mary_components(self.original)["speech"])
        self.assertIn("Corrija apenas [AÇÃO]", correct.call_args.args[1])
        self.assertEqual(director.call_count, 2)
        self.assertIn("Omita estes campos: objetivos_guia", director.call_args.kwargs["messages"][-1]["content"])

    def test_director_retry_does_not_regenerate(self):
        for bad_result in ({"technical_issue": "Citação inválida"}, {"parse_error": "JSON inválido"}):
            with self.subTest(bad_result=bad_result):
                director = Mock(side_effect=[bad_result, {"fulfilled": True}])
                correct = Mock()
                self.run_guard(director, correct)
                self.assertEqual(director.call_count, 2)
                self.assertIn("technical_feedback", director.call_args.kwargs)
                correct.assert_not_called()

    def test_identical_candidate_stops_without_revalidation(self):
        director = Mock(return_value={"fulfilled": False, "failed_components": ["action"]})
        correct = Mock(return_value=self.original)
        with self.assertRaisesRegex(OpenRouterError, "já avaliada"):
            self.run_guard(director, correct)
        director.assert_called_once()
        correct.assert_called_once()

    @patch("direct_semantic_director.chat")
    def test_required_speaker_is_checked_locally(self, call):
        result = validate_direct_semantic_turn(
            api_key="test", model="test", fallback_model=None,
            row={"speech_guide": "Interpretar Mary: Oi.\nInterpretar Professora Débora : Bom dia."},
            interpretation={}, mary_text="Mary: Oi.",
        )
        self.assertTrue(result["local"])
        self.assertEqual(result["failed_components"], ["speech"])
        self.assertIn("Débora", result["missing"])
        call.assert_not_called()


class InteractionBudgetTests(TestCase):
    @patch("openrouter_client.requests.post")
    def test_retry_is_blocked_before_second_http_request(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {
            "choices": [{"message": {"content": ""}}],
            "usage": {"total_tokens": 1300},
        }
        with patch.dict("os.environ", {"MAX_INTERACTION_TOKENS": "2200"}), interaction_budget():
            with self.assertRaisesRegex(OpenRouterError, "Orçamento"):
                chat(api_key="test", model="test", messages=[{"role": "user", "content": "oi"}])
            self.assertEqual(budget_status()["used"], 1300)
        post.assert_called_once()

    def test_simultaneous_interactions_have_separate_budgets(self):
        def turn(tokens):
            with interaction_budget():
                account_request({"total_tokens": tokens}, estimate=100)
                return budget_status()["used"]

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(list(executor.map(turn, (12, 45))), [12, 45])
        self.assertEqual(budget_status(), {})



class IsolatedSceneRegressionTests(TestCase):
    def test_scene_prompt_does_not_receive_current_speech_or_future_rows(self):
        from direct_script import build_isolated_scene_messages
        row = {"action_guide": "Silvia serve duas taças. Elas brindam.",
               "thought_guide": "Que venham as aventuras.",
               "speech_guide": "Interpretar Mary: vamos desfazer as malas MARCADOR_EXCLUSIVO",
               "relevant_facts": "As amigas entraram na cabine.",
               "negative_prompt": "Não iniciar outra atividade."}
        prompt = "\n".join(m["content"] for m in build_isolated_scene_messages(row=row))
        self.assertIn("Silvia serve duas taças", prompt)
        self.assertIn("Que venham as aventuras", prompt)
        self.assertNotIn("MARCADOR_EXCLUSIVO", prompt)
        self.assertNotIn("desfazer as malas", prompt)

    def test_isolated_repair_preserves_speech_and_restores_fixed_order(self):
        original = "[AÇÃO]\nMary abre a mala.\n[PENSAMENTO]\nQue alegria.\n[FALA]\nMary: Vamos desfazer as malas."
        replacement = "[AÇÃO]\nSilvia serve as taças.\n[PENSAMENTO]\nQue alegria.\n[FALA]\nMary: Vamos desfazer as malas."
        validate = Mock(side_effect=[
            {"fulfilled": False, "failed_components": ["action"], "missing": "Ação antecipada"},
            {"fulfilled": True},
        ])
        isolated = Mock(return_value=replacement)
        legacy = Mock(side_effect=AssertionError("Legacy correction must not run"))
        final, _ = validate_and_repair(original, validate=validate, correct=legacy,
                                       audit=Mock(), ordered=True, isolated_correct=isolated)
        self.assertEqual(parse_mary_components(final)["speech"], "Mary: Vamos desfazer as malas.")
        self.assertEqual(parse_mary_components(final)["action"], "Silvia serve as taças.")
        self.assertLess(final.index("[AÇÃO]"), final.index("[PENSAMENTO]"))
        self.assertLess(final.index("[PENSAMENTO]"), final.index("[FALA]"))
        self.assertEqual(isolated.call_args.args[1], {"action"})
        legacy.assert_not_called()



class SceneEfficiencyTests(TestCase):
    def test_duplicate_thought_is_removed_and_missing_action_is_detected(self):
        from output_filter import parse_isolated_scene, isolated_scene_issue
        parts = parse_isolated_scene("[PENSAMENTO] Finalmente.\n[PENSAMENTO] Finalmente.")
        self.assertEqual(parts["thought"], "Finalmente.")
        self.assertTrue(isolated_scene_issue(parts, action_required=True))
        self.assertFalse(isolated_scene_issue(parts, action_required=False))

    def test_director_deepseek_initial_and_recovery_budgets(self):
        from openrouter_client import _request_config
        model = "deepseek/deepseek-v4.1-flash-1017"
        self.assertEqual(_request_config(model, "SEMANTIC_DIRECTOR", 2600, recovery=False)["max_tokens"], 2600)
        self.assertGreaterEqual(_request_config(model, "SEMANTIC_DIRECTOR", 2600, recovery=True)["max_tokens"], 4500)


class IsolatedSceneSanitationTests(TestCase):
    def test_logged_line_three_example_is_removed(self):
        from output_filter import parse_isolated_scene, isolated_scene_issue
        raw = ('"\n\nSilvia serve as taças.\n\nExemplo:\n'
               '[AÇÃO]\nDescrição breve.\n[PENSAMENTO]\nPensamento em primeira pessoa.\n\n'
               '[AÇÃO]\nSilvia enche as taças.\n[PENSAMENTO]\nQue venham as aventuras.')
        parts = parse_isolated_scene(raw)
        self.assertEqual(parts["action"], "Silvia enche as taças.")
        self.assertEqual(parts["thought"], "Que venham as aventuras.")
        self.assertFalse(isolated_scene_issue(parts, action_required=True))

    def test_logged_line_two_echo_is_rejected(self):
        from output_filter import parse_isolated_scene, isolated_scene_issue
        raw = ("Gere [AÇÃO] e [PENSAMENTO] conforme as instruções. Não marque [FALA].\n"
               "[AÇÃO]: Mary para diante da cabine.\n[PENSAMENTO]: Finalmente.")
        self.assertTrue(isolated_scene_issue(parse_isolated_scene(raw), action_required=True))

    def test_logged_line_four_contract_echo_is_rejected(self):
        from output_filter import parse_isolated_scene, isolated_scene_issue
        raw = ("Gere [AÇÃO] e [PENSAMENTO] em português. A descrição-guia é soberana. "
               "Não escreva falas, nem marque [FALA].")
        self.assertTrue(isolated_scene_issue(parse_isolated_scene(raw), action_required=True))

    def test_distinct_duplicate_blocks_are_rejected(self):
        from output_filter import parse_isolated_scene, isolated_scene_issue
        raw = "[AÇÃO]\nMary abre a porta.\n[AÇÃO]\nMary fecha a porta."
        self.assertTrue(isolated_scene_issue(parse_isolated_scene(raw), action_required=True))

    def test_placeholder_only_is_rejected(self):
        from output_filter import parse_isolated_scene, isolated_scene_issue
        raw = "[AÇÃO]\nDescrição breve.\n[PENSAMENTO]\nPensamento em primeira pessoa."
        self.assertTrue(isolated_scene_issue(parse_isolated_scene(raw), action_required=False))

    def test_clean_scene_preserved(self):
        from output_filter import parse_isolated_scene, isolated_scene_issue
        raw = "[AÇÃO]: Mary abre a porta.\n[PENSAMENTO]: Finalmente."
        parts = parse_isolated_scene(raw)
        self.assertEqual(parts, {"action": "Mary abre a porta.", "thought": "Finalmente.", "speech": ""})
        self.assertFalse(isolated_scene_issue(parts, action_required=True))


class IsolatedPhysicalFeedbackTests(TestCase):
    def test_only_current_guide_clauses_are_forwarded(self):
        from generation_guard import isolated_authorial_pending
        feedback = {"missing_authorial_actions": [
            "Elas brindam ao início do cruzeiro", "Mary abre a mala",
        ], "pendência": "FALA-GUIA: informação futura"}
        guide = "Silvia serve as taças. Elas brindam ao início do cruzeiro."
        self.assertEqual(isolated_authorial_pending(feedback, guide),
                         ["Elas brindam ao início do cruzeiro"])

    def test_guard_transmits_pending_action_and_preserves_other_channels(self):
        from generation_guard import isolated_authorial_pending
        original = ("[AÇÃO]\nSilvia ergue sua taça.\n[PENSAMENTO]\nFinalmente.\n"
                    "[FALA]\nMary: Um brinde!")
        revised = original.replace("Silvia ergue sua taça.", "As duas brindam.")
        report = {"fulfilled": False, "failed_components": ["action"],
                  "missing": "Ações obrigatórias sem comprovação",
                  "scene_completion": {"authored_action_evaluations": [
                      {"action": "As duas brindam", "fulfilled": False}]}}
        validate = Mock(side_effect=[report, {"fulfilled": True}])
        def correct(candidate, targets, instructions):
            self.assertEqual(targets, {"action"})
            self.assertEqual(isolated_authorial_pending(json.loads(instructions),
                             "As duas brindam."), ["As duas brindam"])
            return revised
        result, _ = validate_and_repair(original, validate=validate, correct=Mock(),
                                       audit=Mock(), ordered=True, isolated_correct=correct)
        from output_filter import parse_mary_segments
        self.assertEqual(parse_mary_segments(result), parse_mary_segments(revised))
        self.assertEqual(validate.call_count, 2)
