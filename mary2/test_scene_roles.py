"""Role separation at the isolated scene boundary; no Sheets connection required."""
import json
import runpy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openrouter_client import _scene_snapshot


def build(**kwargs):
    with patch.dict(sys.modules, {"persistence": SimpleNamespace(read_authorial_values=None)}):
        module = runpy.run_path(str(Path(__file__).with_name("direct_script.py")))
        return module["build_isolated_scene_messages"](**kwargs)


class SceneRoles(unittest.TestCase):
    def test_separate_request_without_current_speech(self):
        row = dict(interaction_mode="automatico", action_guide="A amiga se senta.",
                   thought_guide="Agora é a hora.", speech_guide="Interpretar Ana: segredo",
                   revelation_policy="segredo", relevant_facts="Primeiro dia.")
        msgs = build(row=row, user_text="Prosseguir", user_scene_direction="segredo")
        self.assertEqual([m["role"] for m in msgs], ["system", "user"])
        self.assertNotIn("segredo", str(msgs))
        self.assertNotIn("Prosseguir", str(msgs))
        self.assertNotIn(row["action_guide"], msgs[0]["content"])
        context = json.loads(_scene_snapshot({"messages": msgs})["scene_context_json"])
        self.assertEqual(context["descricao_guia"], row["action_guide"])
        self.assertEqual(context["pensamento_guia"], row["thought_guide"])
        self.assertEqual(context["fatos_anteriores"], row["relevant_facts"])
        self.assertTrue(context["modo_automatico"])
        self.assertEqual(context["entrada_real"], "")

    def test_no_thought_and_revision_context(self):
        msgs = build(row={"thought_guide": "Sem pensamento", "interaction_mode": "automatico"})
        msgs.extend([{"role": "assistant", "content": "[AÇÃO] Anterior."},
                     {"role": "user", "content": "Revise a ação."}])
        snap = _scene_snapshot({"messages": msgs})
        context = json.loads(snap["scene_context_json"])
        self.assertTrue(context["sem_pensamento"])
        self.assertEqual(context["pensamento_guia"], "")
        self.assertEqual(json.loads(snap["scene_messages_json"]), msgs)
