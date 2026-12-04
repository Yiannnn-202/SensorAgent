"""Tests for LangGraph's constrained sorting-command routing."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import TestCase

import pytest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
  sys.path.insert(0, str(SRC))

pytest.importorskip("langgraph")

from sensoragent.agent.langgraph_sorting import LangGraphSortingRouter


class FakeJsonClient:
  def __init__(self, response: dict) -> None:
    self.response = response
    self.prompts: list[tuple[str, str]] = []

  def complete_json(self, system_prompt: str, user_prompt: str) -> dict:
    self.prompts.append((system_prompt, user_prompt))
    return self.response


class LangGraphSortingRouterTest(TestCase):
  def test_execute_uses_original_command_and_turn_index(self) -> None:
    command = "把左边的螺母放到一号格"
    client = FakeJsonClient({"route": "execute", "clarification": ""})
    calls: list[tuple[str, int]] = []
    router = LangGraphSortingRouter(
      client,
      lambda text, turn: calls.append((text, turn)) or {"success": True},
    )

    result = router.invoke(command, turn_index=3)

    self.assertEqual(result, {"success": True})
    self.assertEqual(calls, [(command, 3)])
    self.assertEqual(client.prompts[0][1], command)

  def test_clarify_route_does_not_dispatch(self) -> None:
    calls: list[tuple[str, int]] = []
    router = LangGraphSortingRouter(
      FakeJsonClient(
        {"route": "clarify", "clarification": "你想分拣哪种物体？"}
      ),
      lambda text, turn: calls.append((text, turn)) or {"success": True},
    )

    result = router.invoke("帮我处理一下", turn_index=0)

    self.assertFalse(result["success"])
    self.assertEqual(result["error"], "MODEL_CLARIFICATION")
    self.assertEqual(calls, [])

  def test_invalid_route_is_reported(self) -> None:
    router = LangGraphSortingRouter(
      FakeJsonClient({"route": "move_robot", "clarification": ""}),
      lambda text, turn: {"success": True},
    )

    with self.assertRaisesRegex(ValueError, "unsupported route"):
      router.invoke("把滚柱放到一号格", turn_index=0)

  def test_empty_command_is_rejected_without_model_call(self) -> None:
    client = FakeJsonClient({"route": "execute", "clarification": ""})
    router = LangGraphSortingRouter(client, lambda text, turn: {"success": True})

    with self.assertRaisesRegex(ValueError, "must not be empty"):
      router.invoke("  ", turn_index=0)
    self.assertEqual(client.prompts, [])
