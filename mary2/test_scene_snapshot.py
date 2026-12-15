import json
import unittest
from unittest.mock import Mock, patch

import openrouter_client as client


class SceneSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.context = {"descricao_guia": "Cabine 4207.", "sem_pensamento": False}
        self.messages = [{"role": "system", "content": "Gere [AÇÃO].\n\nCONTEXTO ISOLADO\n" +
                          json.dumps(self.context, ensure_ascii=False)}]
        self.options = dict(messages=self.messages, api_key="test-secret", call_type="REDACTOR_SCENE",
                            model="deepseek/deepseek-v4.1-flash-1017")
        self.events = []

    def response(self, content):
        r = Mock(status_code=200)
        r.json.return_value = {"choices": [{"finish_reason": "stop",
                                            "message": {"content": content, "reasoning": "private"}}]}
        return r

    def test_empty_stop_and_repeat(self):
        with patch.object(client.requests, "post", return_value=self.response(None)) as post, \
                patch.object(client, "record", self.events.append):
            with self.assertRaises(client.OpenRouterError):
                client.chat(**self.options)
        self.assertEqual(len(self.events), 2)
        for call, event in zip(post.call_args_list, self.events):
            self.assertEqual(event["failure_category"], "EMPTY_STOP")
            self.assertEqual(json.loads(event["scene_context_json"]), self.context)
            self.assertEqual(event["scene_prompt"], self.messages[0]["content"])
            body = json.loads(event["scene_config_json"])
            body["messages"] = json.loads(event["scene_messages_json"])
            self.assertEqual(body, call.kwargs["json"])
            self.assertEqual(body["max_tokens"], 900)
            self.assertNotIn("test-secret", str(event))
            self.assertNotIn("private", str(event))
        self.assertEqual(self.events[0]["scene_request_sha256"], self.events[1]["scene_request_sha256"])

    def test_correction_and_config_change(self):
        self.messages.extend([{"role": "assistant", "content": "Anterior"},
                              {"role": "system", "content": "Corrija ação."}])
        with patch.object(client.requests, "post", return_value=self.response("OK")), \
                patch.object(client, "record", self.events.append):
            for t in (0.6, 0.3):
                self.assertEqual(client.chat(**self.options, temperature=t), "OK")
        self.assertEqual(json.loads(self.events[0]["scene_messages_json"]), self.messages)
        self.assertNotEqual(self.events[0]["scene_request_sha256"], self.events[1]["scene_request_sha256"])

    def test_other_stages_unchanged(self):
        with patch.object(client.requests, "post", return_value=self.response("OK")), \
                patch.object(client, "record", self.events.append):
            client.chat(**{**self.options, "call_type": "REDACTOR"})
        self.assertNotIn("scene_prompt", self.events[0])

    def test_block_records_planned_body(self):
        with patch.object(client.requests, "post") as post, patch.object(client, "can_request", return_value=False), \
                patch.object(client, "record", self.events.append):
            with self.assertRaises(client.OpenRouterError):
                client.chat(**self.options)
        post.assert_not_called()
        self.assertEqual(self.events[0]["status"], "BUDGET_BLOCKED")
        self.assertEqual(json.loads(self.events[0]["scene_messages_json"]), self.messages)
