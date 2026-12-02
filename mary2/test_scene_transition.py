import unittest
from scene_transition import transition_heading, new_transition_heading


class SceneTransitionTests(unittest.TestCase):
    def test_authorial_prefix(self):
        examples = (
            ("Chegando do cruzeiro pelo Caribe: De volta de um cruzeiro de cinco dias pelo Caribe, Mary e Silvia chegam ao apartamento em Camburi.", "Chegando do cruzeiro pelo Caribe"),
            ("Manhã seguinte — UFES: Mary entra na sala.", "Manhã seguinte — UFES"),
            ("Manhã seguinte-UFES: Mary entra na sala.", "Manhã seguinte-UFES"),
            ("De volta ao apartamento: Mary guarda a mala.", "De volta ao apartamento"),
            ("Após o almoço: Mary sai do RU.", "Após o almoço"),
            ("Estúdio de tatuagem: Mary entra: observa o ambiente.", "Estúdio de tatuagem"),
            ("Segunda-feira à noite — Camburi: Mary chega.", "Segunda-feira à noite — Camburi"),
            ("Chegada:\nMary abre a porta.", "Chegada"),
            ("  Novo ambiente : Mary entra. ", "Novo ambiente"),
        )
        for description, expected in examples:
            with self.subTest(description=description):
                self.assertEqual(transition_heading(description), expected)

    def test_clock_is_not_delimiter(self):
        self.assertEqual(transition_heading("19:00 — Quiosque 20: Mary chega."), "19:00 — Quiosque 20")
        self.assertEqual(transition_heading("07:30: Mary sai."), "07:30")
        self.assertEqual(transition_heading("Às 19:00 Mary chega ao quiosque."), "")

    def test_legacy_double_dash(self):
        self.assertEqual(transition_heading("Minutos depois - Estúdio de tatuagem, em Vila Velha - Mary entra."),
                         "Minutos depois — Estúdio de tatuagem, em Vila Velha")

    def test_no_delimiter_or_empty_heading(self):
        for description in ("", None, "Na manhã seguinte, Mary chega à UFES.", ": Mary entra.", "Chegada:"):
            with self.subTest(description=description):
                self.assertEqual(transition_heading(description), "")

    def test_colon_is_reserved_by_author(self):
        self.assertEqual(transition_heading("Mary entra no estúdio: olha ao redor."), "Mary entra no estúdio")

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
