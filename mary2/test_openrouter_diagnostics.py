import unittest
from unittest.mock import Mock, patch

import openrouter_client as client
from token_usage import make_usage_event


def event(content, finish="stop", status="EMPTY_RESPONSE", reasoning=0, **extra):
    return make_usage_event(
        model="test", call_type="REDACTOR_SCENE", attempt=1, duration_ms=1,
        status=status, http_status=200, request_messages=[], request_config={"max_tokens": 900},
        response={"choices": [{"finish_reason": finish, "native_finish_reason": "eos",
                               "message": dict(content=content, **extra)}],
                  "usage": {"completion_tokens": 900, "completion_tokens_details": {"reasoning_tokens": reasoning}}})


class Diagnostics(unittest.TestCase):
    def test_empty_is_not_refusal(self):
        for content, kind in [(None, "null"), (" ", "empty"), ([], "list")]:
            e = event(content)
            self.assertEqual((e["failure_category"], e["content_type"], e["content_length"]),
                             ("EMPTY_STOP", kind, 0))
            self.assertIs(e["refusal_detected"], False)
            self.assertIs(e["reasoning_present"], False)
            self.assertEqual(e["native_finish_reason"], "eos")

    def test_reasoning_and_limits(self):
        e = event("", "length", reasoning=900, reasoning_details=[{"text": "private"}])
        self.assertTrue(e["reasoning_present"])
        self.assertNotIn("private", str(e))
        self.assertEqual(e["failure_category"], "REASONING_EXHAUSTED")
        self.assertEqual(event("", "length")["failure_category"], "EMPTY_LENGTH")
        self.assertEqual(event("abc", "length")["failure_category"], "TRUNCATED")

    def test_refusal_and_filter(self):
        e = event(None, refusal="x" * 600)
        self.assertTrue(e["refusal_detected"])
        self.assertEqual(len(e["refusal_message"]), 500)
        self.assertEqual(e["failure_category"], "STRUCTURED_REFUSAL")
        self.assertEqual(event(None, "content_filter")["failure_category"], "CONTENT_FILTER")
        self.assertEqual(event(None, "error")["failure_category"], "PROVIDER_ERROR")

    def test_visible_text(self):
        e = event([{"text": "abc"}, {"text": "de"}], status="SUCCESS")
        self.assertEqual((e["content_length"], e["failure_category"]), (5, "SUCCESS"))
        self.assertNotIn("abcde", str(e))

    def test_attempt_and_fallback(self):
        def response(text):
            r = Mock(status_code=200)
            r.json.return_value = {"choices": [{"finish_reason": "stop", "message": {"content": text}}]}
            return r
        events = []
        with patch.object(client.requests, "post", side_effect=[response(""), response(""), response("OK")]), \
                patch.object(client, "record", events.append):
            self.assertEqual(client.chat(api_key="fake", model="test", fallback_model="other", messages=[]), "OK")
        self.assertEqual([e["retry_strategy"] for e in events], ["INITIAL", "REPEAT", "FALLBACK_MODEL"])

    def test_local_block(self):
        events = []
        with patch.object(client, "can_request", return_value=False), patch.object(client, "record", events.append):
            with self.assertRaises(client.OpenRouterError):
                client.chat(api_key="fake", model="test", messages=[])
        self.assertEqual(events[0]["failure_category"], "BUDGET_BLOCKED")
        self.assertEqual(events[0]["content_length"], "")
