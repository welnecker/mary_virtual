import json
import unittest
from unittest.mock import patch, Mock
from copy import deepcopy

from cellular_engine import decide, validate_script
from direct_script import ensure_direct_state, current_direct_row, end_after_cellular_refusal
import token_usage
import telegram_pilot as tg


class Decisions(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(decide("POSTERGACAO", 2, 2).result, "INDECISAO_FINAL")
        self.assertEqual(decide("INTERACAO", 5).status, "approved")
        self.assertEqual(decide("INTERACAO", 4, 2).delays, 2)
        self.assertEqual(decide("ACEITE", 5, 2).result, "ACEITE")
        self.assertEqual(decide("RECUSA_DEFINITIVA", 5, 2).status, "declined")
        with self.assertRaises(ValueError):
            decide("indefinido")

    def test_configuration(self):
        with self.assertRaises(ValueError):
            validate_script([{"interaction_mode": "dinamico"}])
        with self.assertRaises(ValueError):
            validate_script([{"interaction_mode": "dinâmico"}, {}])

    def test_parent_terminal_after_reload(self):
        rows = [{"order": i, "_authorial_choices": True} for i in (21, 22)]
        narrative = {}
        state = ensure_direct_state(narrative, rows)
        end_after_cellular_refusal(state, rows)
        rows.append({"order": 23})
        restored = ensure_direct_state(json.loads(json.dumps(narrative)), rows)
        self.assertFalse(current_direct_row(rows, restored))
        self.assertTrue(restored["completed"])

    def test_contact(self):
        self.assertEqual(tg.extract_call_interlocutor({
            "telegram_script": "Celular1",
            "action_guide": "Abre o Telegram, localiza o contato de Donisete e começa a digitar."
        }), "Donisete")


class Dialogue(unittest.TestCase):
    def setUp(self):
        self.session = {}
        self.rows = [
            dict(order=1, interaction_mode="bloqueado", speech_guide="Olá!"),
            dict(order=2, interaction_mode="dinamico", speech_guide="Dialogue.",
                 interlocutor_direction="Obter confirmação do encontro. Na indecisão espere cinco minutos."),
        ]
        def mock(target, **kwargs):
            p = patch(target, **kwargs)
            self.addCleanup(p.stop)
            return p.start()
        p = patch.object(tg.st, "session_state", self.session)
        self.addCleanup(p.stop)
        p.start()
        mock("telegram_pilot._secret", return_value="test")
        mock("telegram_pilot._rows", return_value=self.rows)
        mock("telegram_pilot._allowed_chat", return_value=123)
        mock("telegram_pilot._latest_offset", return_value=0)
        mock("telegram_pilot._send_scene_image")
        self.book = mock("telegram_pilot.open_or_create_book")
        mock("telegram_pilot._credentials", return_value=({}, "test"))
        self.transport = mock("telegram_pilot._telegram")
        self.send = mock("telegram_pilot._send_confirmed_message",
                         return_value={"result": {"message_id": 1}})
        self.analysis = mock("user_understanding_audit.chat")
        self.director = mock("telegram_pilot.validate_direct_semantic_turn",
                             return_value={"fulfilled": True})
        self.writer = mock("telegram_pilot.chat", return_value="[FALA] Olá!")
        self.sink = Mock()
        token = token_usage._SINK.set(self.sink)
        self.addCleanup(token_usage._SINK.reset, token)

    def start(self):
        return tg.ensure_telegram_call("run:21", "Celular1", "fake", "Parceiro")

    def respond(self, intent):
        self.analysis.return_value = json.dumps({"meaning": "resposta", "cellular_intent": intent})
        self.transport.return_value = {"result": [{"update_id": self.send.call_count + 2,
            "message": {"message_id": 20, "text": "texto privado", "chat": {"id": 123}}}]}
        return tg._check_reply("fake")

    def test_delay_and_cleanup(self):
        self.assertEqual(self.start(), "active")
        for count in (1, 2):
            self.respond("POSTERGACAO")
            self.assertEqual(tg._state()["index"], 1)
            self.assertEqual(tg._state()["delays"], count)
            self.assertEqual(len(tg._state()["history"]), 1 + 2 * count)
        self.respond("POSTERGACAO")
        self.assertEqual(self.analysis.call_count, 3)
        self.assertIn("Encerre agora", self.director.call_args.kwargs["row"]["speech_guide"])
        self.assertEqual(tg.telegram_call_status("run:21"), "approved")
        self.assertNotIn("history", tg._state())
        self.assertNotIn("texto privado", str(self.session))
        self.book.assert_not_called()
        tg.release_telegram_call("run:21")
        self.assertEqual(tg.telegram_call_status("run:21"), "finished")

    def test_refusal(self):
        self.start()
        self.respond("RECUSA_DEFINITIVA")
        self.assertEqual(tg.telegram_call_status("run:21"), "declined")
        self.assertNotIn("history", tg._state())
        self.assertEqual(self.start(), "declined")
        self.assertEqual(self.send.call_count, 2)

    def test_approval(self):
        self.start()
        self.respond("ACEITE")
        self.assertEqual(tg.telegram_call_status("run:21"), "approved")
        self.assertIn("confirmação", self.writer.call_args.kwargs["messages"][0]["content"])

    def test_no_persistence(self):
        def reply(**kwargs):
            token_usage.record({"prompt": "privado"})
            return "[FALA] Olá!"
        self.writer.side_effect = reply
        self.start()
        self.respond("ACEITE")
        self.sink.assert_not_called()
        token_usage.record({"normal": True})
        self.sink.assert_called_once_with({"normal": True})

    def test_delivery_error(self):
        self.start()
        history = deepcopy(tg._state()["history"])
        self.send.side_effect = RuntimeError("send failed")
        with self.assertRaises(RuntimeError):
            self.respond("ACEITE")
        self.assertEqual(tg._state()["history"], history)
        self.assertEqual(tg._state()["status"], "reply_error")
        self.assertNotIn("replies", tg._state())

    def test_invalid_classifier_does_not_decide(self):
        self.start()
        with self.assertRaises(ValueError):
            self.respond("invalid")
        self.assertEqual(self.analysis.call_count, 2)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(tg._state()["status"], "reply_error")

    def test_single_line(self):
        self.rows.pop()
        self.assertEqual(self.start(), "approved")

    def test_last_turn_refusal_has_priority(self):
        self.start()
        for _ in range(5):
            self.respond("INTERACAO")
            self.assertEqual(tg._state()["status"], "active")
        self.respond("RECUSA_DEFINITIVA")
        self.assertEqual(tg._state()["status"], "declined")
        self.assertEqual(self.send.call_count, 7)

    def test_received_dynamic_call(self):
        self.rows.pop(0)
        self.rows[0]["order"] = 1
        self.assertEqual(tg.ensure_telegram_call("run:21", "celular_rec1", "fake", "Amiga"), "waiting")
        self.respond("INTERACAO")
        self.assertEqual(tg._state()["replies"], 1)
        self.respond("ACEITE")
        self.assertEqual(tg._state()["status"], "approved")
        self.assertNotIn("history", tg._state())

    def test_six_unresolved_messages(self):
        self.start()
        for _ in range(6):
            self.respond("INTERACAO")
        self.assertEqual(tg._state()["status"], "approved")
        self.assertIn("Encerre agora", self.director.call_args.kwargs["row"]["speech_guide"])
        self.assertNotIn("history", tg._state())

    def test_literal_opening_and_dynamic_reply(self):
        self.rows[0]["speech_guide"] = "Literal Mary: Cadê você?! 😡"
        self.rows[1]["user_suggestion"] = "Explique a demora."
        self.assertEqual(self.start(), "active")
        self.start()
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[1], "Cadê você?! 😡")
        self.assertEqual(self.send.call_args.args[2], self.rows[1])
        self.writer.assert_not_called()
        self.director.assert_not_called()
        self.assertEqual(tg._state()["history"], [{"role": "assistant", "content": "Cadê você?! 😡"}])
        self.respond("ACEITE")
        self.writer.assert_called_once()
        self.director.assert_called_once()
        self.assertEqual(tg._state()["status"], "approved")

    def test_malformed_literal_is_not_sent(self):
        self.rows[0]["speech_guide"] = "Literal Mary: "
        with self.assertRaises(tg._ProcessingFailure):
            self.start()
        self.send.assert_not_called()
        self.assertEqual(tg._state()["history"], [])

    def test_literal_failure_keeps_opening_pending(self):
        self.rows[0]["speech_guide"] = "Literal Mary: Oi!"
        self.send.side_effect = RuntimeError("delivery uncertain")
        with self.assertRaises(RuntimeError):
            self.start()
        self.assertEqual(self.start(), "start_error")
        self.send.assert_called_once()
        self.assertEqual(tg._state()["history"], [])
