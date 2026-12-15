import json
import unittest
from unittest.mock import Mock, patch

import requests
import openrouter_client as client
import provider_catalog as catalog


def completion(name, content=None, finish="stop", **extras):
    r = Mock(status_code=200)
    r.json.return_value = {"provider": name, "choices": [
        {"finish_reason": finish, "message": {"content": content, **extras}}]}
    return r


class Routing(unittest.TestCase):
    def setUp(self):
        self.opts = dict(api_key="secret", model="deepseek/deepseek-v4.1-flash-1017",
                         messages=[{"role": "system", "content": "Cena"}],
                         call_type="REDACTOR_SCENE", temperature=0.6)
        self.events = []
        self.addCleanup(patch.stopall)
        patch.object(catalog, "_expires", 0).start()
        patch.object(catalog, "_names", {}).start()
        self.get = patch.object(requests, "get").start()
        self.get.return_value.json.return_value = {"data": [
            {"name": "Pearl Research", "slug": "pearl-research"},
            {"name": "Relace", "slug": "relace"}]}
        self.post = patch.object(requests, "post").start()
        patch.object(client, "record", self.events.append).start()

    def test_two_failures_then_success_and_reset(self):
        self.post.side_effect = [completion("Pearl Research"), completion("Relace"),
                                 completion("River", "ok"), completion("Relace", "new")]
        self.assertEqual(client.chat(**self.opts), "ok")
        self.assertEqual(client.chat(**self.opts), "new")
        self.get.assert_called_once()
        bodies = [call.kwargs["json"] for call in self.post.call_args_list]
        self.assertNotIn("provider", bodies[0])
        self.assertEqual(bodies[1]["provider"]["ignore"], ["pearl-research"])
        self.assertEqual(bodies[2]["provider"]["ignore"], ["pearl-research", "relace"])
        self.assertEqual(bodies[0], bodies[3])
        self.assertEqual(self.events[2]["provider_preference"], "exclude:pearl-research,relace")
        self.assertEqual(self.events[2]["retry_strategy"], "EXCLUDE_EMPTY_STOP")
        for idx, body in enumerate(bodies):
            self.assertEqual(body["messages"], self.opts["messages"])
            self.assertEqual(body["max_tokens"], 900)
            self.assertEqual(body["temperature"], 0.6)
            self.assertEqual(json.loads(self.events[idx]["scene_config_json"]).get("provider"), body.get("provider"))

    def test_no_fourth_call_even_with_fallback(self):
        self.post.side_effect = [completion(n) for n in ("Pearl Research", "Relace", "River")]
        with self.assertRaises(client.OpenRouterError):
            client.chat(**self.opts, fallback_model="backup")
        self.assertEqual(self.post.call_count, 3)

    def test_budget_applies_to_third_call(self):
        self.post.side_effect = [completion("Pearl Research"), completion("Relace")]
        with patch.object(client, "can_request", side_effect=[True, True, False]):
            with self.assertRaisesRegex(client.OpenRouterError, "Orçamento"):
                client.chat(**self.opts)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.events[-1]["status"], "BUDGET_BLOCKED")

    def test_directory_timeout_preserves_standard_retry(self):
        self.get.side_effect = requests.Timeout()
        self.post.return_value = completion("Relace")
        with self.assertRaises(client.OpenRouterError):
            client.chat(**self.opts)
        self.get.assert_called_once()
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.events[-1]["retry_strategy"], "SLUG_UNRESOLVED")
        self.assertNotIn("provider", self.post.call_args.kwargs["json"])

    def test_duplicate_does_not_unlock_third_attempt(self):
        self.post.return_value = completion("Relace")
        with self.assertRaises(client.OpenRouterError):
            client.chat(**self.opts)
        self.assertEqual(self.post.call_count, 2)

    def test_other_stages_do_not_lookup(self):
        self.post.return_value = completion("Relace")
        with self.assertRaises(client.OpenRouterError):
            client.chat(**{**self.opts, "call_type": "REDACTOR"})
        self.assertEqual(self.post.call_count, 2)
        self.get.assert_not_called()

    def test_filters_and_refusals_do_not_reroute(self):
        for response in (completion("Relace", finish="content_filter"),
                         completion("Relace", refusal="declined")):
            self.post.reset_mock()
            self.post.return_value = response
            with self.assertRaises(client.OpenRouterError):
                client.chat(**self.opts, fallback_model="backup")
            self.assertEqual(self.post.call_count, 1)
        self.get.assert_not_called()

    def test_other_failure(self):
        self.post.return_value = completion("Relace", finish="length")
        with self.assertRaises(client.OpenRouterError):
            client.chat(**self.opts)
        self.assertEqual(self.post.call_count, 2)
        self.get.assert_not_called()
