import importlib
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "mary_studio"), str(ROOT / "mary2")]
from studio_core import new_project, set_parts, review_ok


class StudioGenerationTests(unittest.TestCase):
    def test_writer_adapters_and_editorial_review(self):
        # Exercise the real existing prompt builders and parsers without network
        # or requiring the spreadsheet client / real credentials.
        persistence = types.ModuleType("persistence")
        persistence.read_authorial_values = lambda **_: []
        client = types.ModuleType("openrouter_client")
        client.chat = lambda **_: self.fail("Unexpected live request")
        director = types.ModuleType("direct_semantic_director")
        director.validate_direct_semantic_turn = lambda **_: self.fail("Unexpected live director")
        with patch.dict(sys.modules, {"persistence": persistence, "openrouter_client": client,
                                      "direct_semantic_director": director}):
            # Re-import only these two modules inside the patched environment.
            with patch.dict(sys.modules):
                sys.modules.pop("direct_script", None)
                sys.modules.pop("studio_generation", None)
                mod = importlib.import_module("studio_generation")
                replies = iter([
                    json.dumps({"action_guide": "Mary sorri.", "thought_guide": "Sem pensamento", "speech_guide": ""}),
                    json.dumps({"action_guide": "Mary sorri.", "thought_guide": "Expressar alegria.",
                                "speech_guide": "Interpretar Mary: cumprimenta Silvia."}),
                    "[AÇÃO]\nMary sorri.\n[PENSAMENTO]\nQue bom ver minha amiga.",
                    "[AÇÃO]\nTexto indevido.\n[PENSAMENTO]\nPensamento indevido.\n**[FALA]**\n**Mary:** Oi, amiga!",
                    "[PENSAMENTO]\nEstava com saudade.",
                    json.dumps({"status": "APROVADO", "motivo": "Coerente."}),
                    json.dumps({"instant_memory": "Mary e Silvia presentes.", "relevant_facts": "Mary cumprimentou Silvia."})
                ])
                requests = []
                def request(**kw):
                    requests.append(kw)
                    return next(replies)
                def evaluate(**kw):
                    self.assertEqual(kw["row"]["action_guide"], "Mary sorri.")
                    self.assertEqual(kw["mary_text"], "Mary: Oi, amiga!")
                    return {"fulfilled": True}
                g = mod.Generator("fake", "fake", request=request, director=evaluate)
                p = new_project()
                p.update(script="Teste", brief="Mary sorri e cumprimenta Silvia.")
                p["plan"] = g.plan(p)
                p["parts"].update(g.scene(p))
                p["parts"]["speech"] = g.speech(p)
                self.assertNotIn("cumprimenta Silvia", requests[2]["messages"][1]["content"])
                self.assertEqual(p["parts"]["speech"], "Mary: Oi, amiga!")
                self.assertEqual(p["parts"]["action"], "Mary sorri.")
                self.assertEqual(p["parts"]["thought"], "Que bom ver minha amiga.")
                self.assertNotIn("Repita [FALA] ou [AÇÃO]", requests[3]["messages"][0]["content"])
                self.assertEqual(mod.extract_verbal("**Mary**: Oi, amiga!", p["plan"]["speech_guide"]),
                                 "Mary: Oi, amiga!")
                with self.assertRaisesRegex(ValueError, "Nenhuma fala"):
                    mod.extract_verbal("[AÇÃO] Mary sorri.", p["plan"]["speech_guide"])
                with self.assertRaisesRegex(ValueError, "sequência"):
                    mod.extract_verbal("[FALA] Silvia: Oi!", p["plan"]["speech_guide"])
                retry = iter(["[AÇÃO] Mary sorri.", "Mary: Oi, amiga!"])
                retry_g = mod.Generator("fake", "fake", request=lambda **kw: next(retry), director=evaluate)
                self.assertEqual(retry_g.speech(p), "Mary: Oi, amiga!")
                original = p["parts"].copy()
                set_parts(p, {**p["parts"], **g.scene(p, ("thought",), "Mais conciso")})
                self.assertEqual(p["parts"]["action"], original["action"])
                self.assertEqual(p["parts"]["speech"], original["speech"])
                p["review"] = g.review(p)
                self.assertTrue(review_ok(p))
                self.assertIn("Mary sorri e cumprimenta Silvia.", requests[-1]["messages"][1]["content"])
                self.assertIn("cumprimentou", g.summarize(p)["relevant_facts"])
                self.assertEqual(len(requests), 7)
                self.assertIn("Guias obrigatórios ausentes", requests[1]["messages"][-1]["content"])
                # A persistent planner failure is an explicit error, never a description-only export.
                failed = mod.Generator("fake", "fake", request=lambda **kw: json.dumps({
                    "action_guide": "Mary sorri.", "thought_guide": "Sem pensamento", "speech_guide": ""
                }), director=evaluate)
                with self.assertRaisesRegex(ValueError, "Planejamento incompleto"):
                    failed.plan(p)


if __name__ == "__main__":
    unittest.main()
