"""Tests for OpenAI-compatible client configuration and authentication."""

from __future__ import annotations

import os
from unittest import TestCase
from unittest.mock import Mock, patch

from sensoragent.integrations.llm import (
  LlmConfig,
  OpenAICompatibleClient,
  load_llm_config_from_env,
)


class LlmIntegrationTest(TestCase):
  @patch.dict(
    os.environ,
    {
      "SENSORAGENT_LLM_PROVIDER": "openai",
      "SENSORAGENT_LLM_API_KEY": "test-key",
    },
    clear=True,
  )
  def test_openai_provider_uses_openai_defaults(self) -> None:
    config = load_llm_config_from_env()

    self.assertEqual(config.base_url, "https://api.openai.com/v1")
    self.assertEqual(config.model, "gpt-4o-mini")

  def test_client_sends_bearer_token_to_chat_completions(self) -> None:
    response = Mock(status_code=200)
    response.json.return_value = {
      "choices": [{"message": {"content": '{"ok": true}'}}]
    }
    client = OpenAICompatibleClient(
      LlmConfig(
        provider="openai",
        base_url="https://api.openai.com/v1",
        api_key="test-key",
        model="gpt-4o-mini",
      )
    )

    with patch("requests.post", return_value=response) as post:
      result = client.complete_json("system", "user")

    self.assertEqual(result, {"ok": True})
    self.assertEqual(
      post.call_args.args[0],
      "https://api.openai.com/v1/chat/completions",
    )
    self.assertEqual(
      post.call_args.kwargs["headers"]["Authorization"],
      "Bearer test-key",
    )
