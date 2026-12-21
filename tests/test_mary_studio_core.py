import csv
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mary_studio"))
from studio_core import *

class StudioCoreTests(unittest.TestCase):
    def setUp(self):
        self.p = new_project()
        self.p.update(script="Teste", brief="Duas amigas conversam.")
        self.p["context"].update(style="Humor", physical_memory="Traço estável", relevant_facts="Fatos prévios")
        self.p["plan"] = {"input_digest": input_digest(self.p)}
        set_parts(self.p, {"action": "Mary sorri.", "thought": "Que bom.", "speech": "Mary: Oi!\nSilvia: Olá."})
        self.p["review"] = {"ok": True, "digest": candidate_digest(self.p)}

    def test_exact_twenty_columns_and_multiline(self):
        row = sheet_row(self.p)
        self.assertEqual(len(row), 20)
        self.assertEqual(row[4], "Interpretar Mary: Oi!\nInterpretar Silvia: Olá.")
        self.assertEqual(row[12], "Fatos prévios")
        self.assertEqual(list(csv.reader(io.StringIO(tsv([row])), delimiter="\t"))[0], row)

    def test_frozen_approval(self):
        self.assertTrue(review_ok(self.p))
        set_parts(self.p, {**self.p["parts"], "thought": "Outra ideia."})
        self.assertFalse(review_ok(self.p))
        self.assertEqual(self.p["parts"]["action"], "Mary sorri.")
        self.assertEqual(self.p["versions"][0]["thought"], "Que bom.")

    def test_context_change_invalidates(self):
        self.p["context"]["style"] = "Outro tom"
        self.assertFalse(review_ok(self.p))
        with self.assertRaises(ValueError):
            check_plan(self.p)

    def test_memory_toggle(self):
        self.p["include_memory"]["physical_memory"] = False
        self.assertEqual(sheet_row(self.p)[14], "")
        self.assertEqual(self.p["context"]["physical_memory"], "Traço estável")
        self.assertFalse(review_ok(self.p))

    def test_variants_grouped_and_duplicate_guard(self):
        approve_variant(self.p)
        rows = variant_rows(self.p)
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({r[4] for r in rows}), 1)
        with self.assertRaises(ValueError):
            approve_variant(self.p)

    def test_advance_updates_only_local_and_facts(self):
        advance(self.p, {"instant_memory": "Sentadas", "relevant_facts": "Conversaram"})
        self.assertEqual(self.p["order"], 2)
        self.assertEqual(len(self.p["history"]), 1)
        self.assertEqual(self.p["context"]["physical_memory"], "Traço estável")
        self.assertFalse(self.p["include_memory"]["physical_memory"])
        self.assertEqual(self.p["context"]["instant_memory"], "Sentadas")
        self.assertFalse(any(self.p["parts"].values()))

    def test_restore_invalidates_review(self):
        q = restore_project(dump_project(self.p))
        self.assertEqual(q["parts"], self.p["parts"])
        self.assertFalse(review_ok(q))

    def test_incomplete_output_cannot_be_approved_or_exported(self):
        self.p["parts"]["thought"] = ""
        self.p["parts"]["speech"] = ""
        self.p["review"] = {"ok": True, "digest": candidate_digest(self.p)}
        self.assertFalse(review_ok(self.p))
        with self.assertRaisesRegex(ValueError, "pensamento"):
            sheet_row(self.p)

    def test_author_can_explicitly_disable_channels(self):
        self.p["required_channels"].update(thought=False, speech=False)
        self.p["parts"].update(thought="", speech="")
        row = sheet_row(self.p)
        self.assertEqual(row[3:5], ["Sem pensamento", ""])

    def test_formulas_are_not_executed(self):
        self.assertEqual(tsv([["=1+1"]]), "'=1+1\n")
        with self.assertRaises(ValueError):
            named_guide("Não há um rótulo de personagem.")

if __name__ == "__main__":
    unittest.main()
