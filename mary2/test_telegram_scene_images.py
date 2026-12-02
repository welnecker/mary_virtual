"""Regressões de mídia Telegram; sem rede ou LLM."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
import telegram_pilot as tg
from scene_images import find_scene_image


class TelegramSceneImageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.row = {"order": 3, "script_name": "Recebido3"}
        self.state = {"script_name": "Recebido3", "last_message_id": 10}

    def image(self, filename):
        path = self.folder / filename
        Image.new("RGB", (20, 30), "white").save(path, format="WEBP")
        return path

    def lookup(self, script, order, *, hurt=False):
        return find_scene_image(script, order, hurt=hurt, folder=self.folder)

    def test_optional_missing_image(self):
        with patch.object(tg, "find_scene_image", side_effect=self.lookup), \
             patch.object(tg, "_telegram") as send:
            tg._send_scene_image(self.state, self.row, 123)
        send.assert_not_called()

    def test_photo_is_jpeg_and_sent_only_once(self):
        self.image("Recebido3_003.webp")
        with patch.object(tg, "find_scene_image", side_effect=self.lookup), \
             patch.object(tg, "_telegram", return_value={"result": {"message_id": 11}}) as send, \
             patch.object(tg, "_audit_event") as audit:
            tg._send_scene_image(self.state, self.row, 123)
            tg._send_scene_image(self.state, self.row, 123)
            tg._send_scene_image(self.state, self.row, 123, hurt=True)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args, ("sendPhoto", {"chat_id": 123}))
        photo = send.call_args.kwargs["files"]["photo"]
        self.assertEqual(photo[2], "image/jpeg")
        self.assertTrue(photo[1].startswith(bytes.fromhex("ffd8")))
        self.assertEqual(self.state["last_message_id"], 10)
        self.assertEqual(audit.call_args.args[1], "scene_image_sent")

    def test_hurt_variant_is_distinct(self):
        self.image("Recebido3_003.webp")
        self.image("Recebido3_003_orgulho.webp")
        with patch.object(tg, "find_scene_image", side_effect=self.lookup), \
             patch.object(tg, "_telegram", return_value={"result": {"message_id": 11}}) as send, \
             patch.object(tg, "_audit_event"):
            tg._send_scene_image(self.state, self.row, 123)
            tg._send_scene_image(self.state, self.row, 123, hurt=True)
            tg._send_scene_image(self.state, self.row, 123, hurt=True)
        self.assertEqual(send.call_count, 2)

    def test_failed_photo_does_not_retry_or_change_cursor(self):
        self.image("Recebido3_003.webp")
        self.state["index"] = 3
        with patch.object(tg, "find_scene_image", side_effect=self.lookup), \
             patch.object(tg, "_telegram", side_effect=RuntimeError("offline")) as send, \
             patch.object(tg, "_audit_event") as audit:
            tg._send_scene_image(self.state, self.row, 123)
            tg._send_scene_image(self.state, self.row, 123)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(self.state["index"], 3)
        self.assertEqual(audit.call_args.args[1], "scene_image_error")

    def test_multipart_transport(self):
        with patch.object(tg, "_secret", return_value="fake"), \
             patch.object(tg.requests, "post") as post:
            post.return_value.ok = True
            post.return_value.json.return_value = {"ok": True, "result": {"message_id": 11}}
            tg._telegram("sendPhoto", {"chat_id": 123}, files={"photo": ("a.jpg", b"image", "image/jpeg")})
        self.assertEqual(post.call_args.kwargs["data"], {"chat_id": 123})
        self.assertIn("files", post.call_args.kwargs)
        self.assertNotIn("json", post.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
