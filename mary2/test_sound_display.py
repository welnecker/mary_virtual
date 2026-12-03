import unittest
from sound_display import format_sound_markdown, format_sound_html, telegram_sound_entities
from direct_script import inline_sounds_from_guide


class SoundDisplayTests(unittest.TestCase):
    def test_authorial_sound(self):
        sounds = inline_sounds_from_guide("Interpretar: Mary esbarra. §Sflish!!§")
        self.assertEqual(format_sound_markdown("Cuidado... Sflish!!", sounds),
                         "Cuidado... ***Sflish!!***")

    def test_only_authored_present_sounds(self):
        self.assertEqual(format_sound_markdown("Oi! smack! Ai!", ["smack!", "toc!"]),
                         "Oi! ***smack!*** Ai!")
        self.assertEqual(format_sound_markdown("smack! Ai!", []), "smack! Ai!")

    def test_case_and_word_boundary(self):
        self.assertEqual(format_sound_markdown("smack! smack! unsmack!", ["SMACK!"]),
                         "***smack!*** ***smack!*** unsmack!")

    def test_action_html_escapes(self):
        self.assertEqual(format_sound_html("<x> Sflish!!", ["Sflish!!"]),
                         "&lt;x&gt; <b><i>Sflish!!</i></b>")

    def test_telegram_utf16_offsets(self):
        self.assertEqual(telegram_sound_entities("💭 Sflish!!", ["Sflish!!"]),
                         [{"type": "bold", "offset": 3, "length": 8},
                          {"type": "italic", "offset": 3, "length": 8}])

    def test_already_emphasized(self):
        self.assertEqual(format_sound_markdown("***Sflish!!***", ["Sflish!!"]),
                         "***Sflish!!***")


if __name__ == "__main__":
    unittest.main()
