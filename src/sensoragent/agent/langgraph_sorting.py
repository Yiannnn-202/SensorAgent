"""LangGraph routing for high-level sorting requests."""

from __future__ import annotations

from typing import Callable, Protocol, TypedDict


class JsonCompletionClient(Protocol):
  def complete_json(self, system_prompt: str, user_prompt: str) -> dict: ...


_ROUTER_PROMPT = """\
You are a routing gate for a robot sorting application.
Return a JSON object with keys "route" and "clarification".
Set route to "execute" only when the user's request is a clear sorting,
pick/place, status, or exit request. Otherwise set route to "clarify" and ask
one concise question in the user's language.
Do not rewrite or expand the user's request. The application will pass the
original text to its local command grounder and safety-checked workflow.
Do not provide coordinates, robot actions, or workflow names.
For route "execute", set clarification to an empty string.
"""


class _SortingState(TypedDict):
  command: str
  turn_index: int
  route: str
  clarification: str
  result: dict


class LangGraphSortingRouter:
  """Use LangGraph to gate commands before the existing local sorting flow."""

  def __init__(
    self,
    client: JsonCompletionClient,
    command_handler: Callable[[str, int], dict],
  ) -> None:
    from langgraph.graph import END, START, StateGraph

    self._client = client
    self._command_handler = command_handler

    graph = StateGraph(_SortingState)
    graph.add_node("route", self._route)
    graph.add_node("execute", self._execute)
    graph.add_edge(START, "route")
    graph.add_conditional_edges(
      "route",
      self._route_destination,
      {"execute": "execute", "finish": END},
    )
    graph.add_edge("execute", END)
    self._graph = graph.compile()

  def invoke(self, command: str, *, turn_index: int) -> dict:
    if not command.strip():
      raise ValueError("command must not be empty")

    state = self._graph.invoke(
      {
        "command": command,
        "turn_index": turn_index,
        "route": "",
        "clarification": "",
        "result": {},
      }
    )
    if state["route"] == "clarify":
      return {
        "type": "clarification",
        "success": False,
        "turn_index": turn_index,
        "transcript": command.strip(),
        "error": "MODEL_CLARIFICATION",
        "clarification": state["clarification"],
      }
    return state["result"]

  def _route(self, state: _SortingState) -> dict[str, str]:
    response = self._client.complete_json(_ROUTER_PROMPT, state["command"])
    route = response.get("route")
    clarification = response.get("clarification", "")
    if not isinstance(route, str) or route not in {"execute", "clarify"}:
      raise ValueError("LangGraph router returned an unsupported route")
    if not isinstance(clarification, str):
      raise ValueError("LangGraph router returned an invalid clarification")
    if route == "clarify" and not clarification.strip():
      raise ValueError("LangGraph router must provide a clarification")
    return {"route": route, "clarification": clarification}

  @staticmethod
  def _route_destination(state: _SortingState) -> str:
    return "execute" if state["route"] == "execute" else "finish"

  def _execute(self, state: _SortingState) -> dict[str, dict]:
    return {
      "result": self._command_handler(state["command"], state["turn_index"]),
    }
