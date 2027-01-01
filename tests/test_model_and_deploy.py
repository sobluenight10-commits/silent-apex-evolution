from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from apify_client import ApifyAPIError, ApifyClient
from llm import LLMError, complete_json


class Response:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


class SolClientTests(unittest.TestCase):
    @patch.dict(os.environ, {"LLM_API_KEY": "secret-key", "LLM_BASE_URL": "https://openrouter.ai/api/v1", "LLM_MODEL": "openai/gpt-6.2-sol"}, clear=False)
    @patch("llm.requests.post")
    def test_sol_uses_reasoning_not_legacy_temperature(self, post):
        post.return_value = Response(200, {"choices": [{"message": {"content": '{"candidate": {}}'}}]})
        result = complete_json("system", {"task": "test"})
        self.assertEqual(result, {"candidate": {}})
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["model"], "openai/gpt-6.2-sol")
        self.assertNotIn("temperature", payload)
        self.assertEqual(payload["reasoning_effort"], "medium")
        self.assertEqual(payload["verbosity"], "low")
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    @patch.dict(os.environ, {"LLM_API_KEY": "secret-key", "LLM_BASE_URL": "https://openrouter.ai/api/v1", "LLM_MODEL": "openai/gpt-6.2-sol"}, clear=False)
    @patch("llm.requests.post")
    def test_structured_output_retry_removes_only_response_format(self, post):
        post.side_effect = [
            Response(400, {"error": {"message": "response_format unsupported"}}),
            Response(200, {"choices": [{"message": {"content": '{"ok": true}'}}]}),
        ]
        self.assertEqual(complete_json("system", {}), {"ok": True})
        second = post.call_args_list[1].kwargs["json"]
        self.assertNotIn("response_format", second)
        self.assertNotIn("temperature", second)
        self.assertEqual(second["reasoning_effort"], "medium")

    @patch.dict(os.environ, {"LLM_API_KEY": "secret-key", "LLM_BASE_URL": "https://openrouter.ai/api/v1", "LLM_MODEL": "openai/gpt-6.2-sol"}, clear=False)
    @patch("llm.requests.post")
    def test_provider_error_never_echoes_api_key(self, post):
        post.return_value = Response(402, {"error": {"message": "failed for secret-key"}})
        with self.assertRaises(LLMError) as caught:
            complete_json("system", {})
        self.assertNotIn("secret-key", str(caught.exception))
        self.assertIn("[redacted]", str(caught.exception))


class DeployClientTests(unittest.TestCase):
    def test_create_actor_omits_unsupported_max_items_run_option(self):
        client = ApifyClient("secret-token")
        captured = {}

        def request(method, url, operation, **kwargs):
            captured.update(kwargs["json"])
            return Response(200, {"data": {"id": "actor"}})

        client._request = request
        files = {"Dockerfile": "FROM python", ".actor/actor.json": "{}"}
        client.create_canary_actor({"actor_name": "valid-name", "title": "Title", "description": "Description"}, files)
        self.assertNotIn("maxItems", captured["defaultRunOptions"])
        self.assertEqual(captured["defaultRunOptions"]["memoryMbytes"], 512)

    def test_api_error_has_sanitized_operation_detail(self):
        class Session:
            def request(self, *args, **kwargs):
                return Response(400, {"error": {"message": "bad field; token secret-token"}})

        client = ApifyClient("secret-token", Session())
        with self.assertRaises(ApifyAPIError) as caught:
            client._request("POST", "https://api.apify.com/v2/actors", "create_actor")
        self.assertEqual(caught.exception.operation, "create_actor")
        self.assertNotIn("secret-token", str(caught.exception))
        self.assertIn("[redacted]", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
