import unittest
from scene_transition import transition_heading, new_transition_heading


class SceneTransitionTests(unittest.TestCase):
    def test_explicit_heading(self):
        self.assertEqual(transition_heading("Manhã seguinte — UFES: Mary entra na sala."),
                         "Manhã seguinte — UFES")
        self.assertEqual(transition_heading("Manhã seguinte-UFES: Mary entra na sala."),
                         "Manhã seguinte — UFES")
        self.assertEqual(transition_heading("Minutos depois - Estúdio de tatuagem, em Vila Velha - Mary entra."),
                         "Minutos depois — Estúdio de tatuagem, em Vila Velha")
        self.assertEqual(transition_heading("Segunda-feira à noite — Camburi: Mary chega."),
                         "Segunda-feira à noite — Camburi")
        self.assertEqual(transition_heading("19:00 — Quiosque 20: Mary chega."),
                         "19:00 — Quiosque 20")

    def test_no_inference_from_prose(self):
        self.assertEqual(transition_heading("Mary entra no estúdio: olha ao redor."), "")
        self.assertEqual(transition_heading("Na manhã seguinte, Mary chega à UFES."), "")
        self.assertEqual(transition_heading("Mary — UFES: chega."), "")

    def test_once_per_line_and_instance(self):
        row = {"order": 31, "line_id": "linha_31",
               "action_guide": "Minutos depois — Estúdio: Mary entra."}
        heading = "Minutos depois — Estúdio"
        record = {"chapter_instance_id": "a", "image_order": 31, "caption": heading}
        self.assertEqual(new_transition_heading(row, [], "a"), heading)
        self.assertEqual(new_transition_heading(row, [record], "a"), "")
        self.assertEqual(new_transition_heading(row, [record], "b"), heading)
        self.assertEqual(new_transition_heading({**row, "line_id": "loop_orgulho_ferido"}, [], "a"), "")


if __name__ == "__main__":
    unittest.main()
