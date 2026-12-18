"""Row-scoped memory in the main sheet, including alternative paths."""
import unittest
from unittest.mock import patch
import direct_script as script
import direct_semantic_director as director


def load(records, sheet="MINHA_SUGESTAO"):
    header = ["Ordem", "Roteiro", "Fala-guia", "Conflito",
              "MEMÓRIA PERMANENTE-GLOBAL", "MEMÓRIA FÍSICA-GLOBAL"]
    data = [header] + [[str(n), name, "Interpretar Mary: Oi.", *cells]
                       for n, name, *cells in records]
    with patch.object(script, "read_authorial_values", return_value=data):
        return script.load_direct_script_rows(service_account_info={"test": True},
            spreadsheet_id="test", worksheet_name=sheet, script_name="Teste")


class LineMemory(unittest.TestCase):
    def test_each_prompt_uses_only_the_current_cells(self):
        rows = load([(1, "Teste", "", "CasaA", ""),
                     (33, "Teste", "", "", "FisicoB"),
                     (34, "Teste", "", "  "),
                     (38, "Teste", "", "CasaC", "FisicoD")])
        markers = {"CasaA", "FisicoB", "CasaC", "FisicoD"}
        for row, expected in zip(rows, [{"CasaA"}, {"FisicoB"}, set(), {"CasaC", "FisicoD"}]):
            with self.subTest(order=row["order"]):
                scene = script.build_isolated_scene_messages(row=row)
                speech = script.build_direct_writer_prompt(row=row, all_rows=rows,
                    user_text="Prosseguir", speech_only=True)
                with patch.object(director, "chat", side_effect=RuntimeError("mock")) as chat:
                    with self.assertRaisesRegex(RuntimeError, "mock"):
                        director.validate_direct_semantic_turn(api_key="mock", model="mock",
                            fallback_model=None, row=row, interpretation={}, mary_text="Mary: Oi.")
                for payload in (scene, speech, chat.call_args.kwargs["messages"]):
                    self.assertEqual({m for m in markers if m in str(payload)}, expected)
                self.assertNotIn("MEMÓRIA FÍSICA DE MARY", speech)

    def test_conflict_does_not_seed_other_rows(self):
        rows = load([(1, "Teste", "conflito"), (2, "conflito", "", "X", "Y"),
                     (3, "Teste", "")])
        self.assertEqual([(r["permanent_memory"], r["physical_memory"]) for r in rows],
                         [("", ""), ("X", "Y"), ("", "")])

    def test_default_sheet(self):
        rows = load([(1, "Teste", ""), (2, "Teste", "", "X", "Y")], "")
        self.assertEqual(rows[0]["physical_memory"], "")
        self.assertEqual(rows[0]["permanent_memory"], "")
