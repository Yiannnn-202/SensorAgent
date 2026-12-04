"""Tests for backend-neutral robot tools and skills."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock

import requests

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
  sys.path.insert(0, str(SRC))

from sensoragent.agent.bootstrap import build_agent_from_config
from sensoragent.config import load_config
from sensoragent.contracts import ContractValidator
from sensoragent.integrations.robot import FakeRobotControlClient, HttpRobotControlClient, RobotCommandResult
from sensoragent.logger import TaskLogger
from sensoragent.schemas import RobotPose, ToolCall, TraceContext
from sensoragent.schemas import ToolResult
from sensoragent.skills.base import SkillContext
from sensoragent.skills import SkillRegistry, SkillRuntime
from sensoragent.skills.robot import (
  RobotPickSkill,
  RobotPlaceSkill,
  build_oriented_pick_plan_from_points,
  build_place_plan,
  build_top_down_pick_plan,
)
from sensoragent.tools import ToolRegistry, ToolRuntime
from sensoragent.tools.robot import (
  GripperCloseTool,
  GripperGetStateTool,
  GripperOpenTool,
  RobotEnsureObservePoseTool,
  RobotPlanOrientedPickTool,
  RobotPlanPlaceTool,
  RobotPlanTopDownPickTool,
  RobotGetStateTool,
  RobotMoveJointsTool,
  RobotMoveLinearTool,
  RobotMovePoseTool,
  RobotStopTool,
)


def _build_runtime():
  client = FakeRobotControlClient()
  registry = ToolRegistry()
  for tool in (
    RobotMoveJointsTool(client),
    RobotMovePoseTool(client),
    RobotMoveLinearTool(client),
    GripperOpenTool(client),
    GripperCloseTool(client),
  ):
    registry.register(tool)
  logger = TaskLogger()
  tool_runtime = ToolRuntime(registry, logger, ContractValidator(ROOT / "contracts"))
  skill_registry = SkillRegistry()
  skill_registry.register(RobotPickSkill())
  skill_registry.register(RobotPlaceSkill())
  return client, SkillRuntime(skill_registry, tool_runtime, logger)


class RobotControlTest(TestCase):
  def test_sim_robot_action_tool_timeouts_cover_configured_bridge_budget(self) -> None:
    bundle = build_agent_from_config(ROOT / "configs" / "competition_sim_ground_truth.yaml")

    self.assertEqual(bundle.tool_registry.get("robot.move_joints").spec.timeout_seconds, 850.0)
    self.assertEqual(bundle.tool_registry.get("gripper.open").spec.timeout_seconds, 130.0)

  def test_pick_and_place_skills_execute_precomputed_plans(self) -> None:
    client, runtime = _build_runtime()
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    place = RobotPose(
      position=(0.50, -0.20, 0.36),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )

    pick_result = runtime.invoke(
      "robot.pick",
      {
        "object_id": "roller_01",
        "plan": build_top_down_pick_plan(grasp).to_dict(),
        "close_opening": 0.02,
      },
      trace,
    )
    place_result = runtime.invoke(
      "robot.place",
      {
        "object_id": "roller_01",
        "target": "bin_2_3",
        "plan": build_place_plan(place).to_dict(),
      },
      trace,
    )

    self.assertTrue(pick_result.success)
    self.assertTrue(place_result.success)
    state = client.get_state().state
    plan = build_place_plan(place)
    lifted_z = max(plan.retreat.position[2], plan.place.position[2] + 0.06)
    self.assertEqual(
      state["arm"]["pose"],
      RobotPose(
        position=(plan.retreat.position[0], plan.retreat.position[1], lifted_z),
        orientation=plan.retreat.orientation,
        frame_id=plan.retreat.frame_id,
      ).to_dict(),
    )
    self.assertEqual(state["gripper"]["status"], "open")

  def test_place_skill_lifts_before_retreating(self) -> None:
    trace = TraceContext()
    place = RobotPose(
      position=(0.50, -0.20, 0.36),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_place_plan(place)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        return ToolResult(tool=name, success=True, output={"completed": True, "state": {"gripper": {"opening": 0.0848}}})

    tool_runtime = StubToolRuntime()
    result = RobotPlaceSkill().run(
      call=Mock(
        input={
          "object_id": "roller_01",
          "target": "bin_2_3",
          "plan": plan.to_dict(),
          "retreat_joints": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertGreaterEqual(len(tool_runtime.calls), 5)
    self.assertEqual(tool_runtime.calls[2][0], "gripper.open")
    self.assertEqual(tool_runtime.calls[3][0], "robot.move_linear")
    lifted_pose = tool_runtime.calls[3][1]["pose"]
    self.assertGreaterEqual(lifted_pose["position"][2], plan.place.position[2] + 0.06)
    self.assertEqual(tool_runtime.calls[4][0], "robot.move_joints")

  def test_pick_skill_falls_back_to_planned_lift_when_cartesian_lift_fails(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if (
          name == "robot.move_linear"
          and input_data.get("pose", {}).get("position") == plan.lift.to_dict()["position"]
        ):
          return ToolResult(
            tool=name,
            success=False,
            error="INCOMPLETE_CARTESIAN_PATH: Cartesian path fraction 0.667 is below 0.980.",
          )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={
          "object_id": "roller_01",
          "plan": plan.to_dict(),
          "close_opening": 0.02,
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertIn(("robot.move_pose", {"pose": plan.lift.to_dict(), "speed": 0.2}), tool_runtime.calls)

  def test_pick_skill_uses_configured_pre_approach_joints_before_opening(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.70710678, 0.70710678, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)
    staging_joints = [-0.625491, 0.049990, 1.435840, 0.0, 1.655755, 2.516105]

  def test_pick_skill_falls_back_to_move_pose_when_pregrasp_fails(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if (
          name == "robot.move_linear"
          and input_data.get("pose", {}).get("position") == plan.pregrasp.to_dict()["position"]
        ):
          return ToolResult(
            tool=name,
            success=False,
            error="INCOMPLETE_CARTESIAN_PATH: Cartesian path fraction 0.429 is below 0.980.",
          )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={
          "object_id": "roller_01",
          "plan": plan.to_dict(),
          "close_opening": 0.02,
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertIn(("robot.move_pose", {"pose": plan.pregrasp.to_dict(), "speed": 0.2}), tool_runtime.calls)

  def test_pick_skill_uses_configured_pre_approach_joints_before_opening(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.70710678, 0.70710678, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)
    staging_joints = [-0.625491, 0.049990, 1.435840, 0.0, 1.655755, 2.516105]

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={
          "object_id": "roller_01",
          "plan": plan.to_dict(),
          "pre_approach_joints": staging_joints,
          "close_opening": 0.02,
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertEqual(
      tool_runtime.calls[0],
      ("robot.move_joints", {"joints": staging_joints, "speed": 0.2}),
    )
    self.assertEqual(tool_runtime.calls[1][0], "gripper.open")

  def test_pick_skill_falls_back_to_planned_waypoints_for_all_sorting_objects(self) -> None:
    trace = TraceContext()
    config = load_config(ROOT / "configs" / "robot_sorting_sim.yaml")

    for object_name, pose_3d in config.scene.objects.items():
      with self.subTest(object_name=object_name):
        profile = {
          **config.scene.release_profiles.get("default", {}),
          **config.scene.release_profiles.get(object_name, {}),
        }
        pick_offset_z = float(profile.get("pick_offset_z", 0.04))
        grasp_orientation = tuple(
          float(value)
          for value in profile.get("grasp_orientation", [0.0, 1.0, 0.0, 0.0])
        )
        grasp = RobotPose(
          position=(
            float(pose_3d[0]),
            float(pose_3d[1]),
            float(pose_3d[2]) + pick_offset_z,
          ),
          orientation=grasp_orientation,
        )
        plan = build_top_down_pick_plan(grasp, pregrasp_distance=0.08)

        class StubToolRuntime:
          def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

          def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
            del trace_context
            self.calls.append((name, input_data))
            position = input_data.get("pose", {}).get("position")
            if (
              name == "robot.move_linear"
              and tuple(position or ())
              in {
                tuple(plan.pregrasp.to_dict()["position"]),
                tuple(plan.grasp.to_dict()["position"]),
              }
            ):
              return ToolResult(
                tool=name,
                success=False,
                error="INCOMPLETE_CARTESIAN_PATH: Cartesian path fraction 0.143 is below 0.980.",
              )
            return ToolResult(tool=name, success=True, output={"completed": True})

        tool_runtime = StubToolRuntime()
        result = RobotPickSkill().run(
          call=Mock(
            input={
              "object_id": object_name,
              "plan": plan.to_dict(),
              "close_opening": 0.02,
            },
            trace=trace,
          ),
          context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
        )

        self.assertTrue(result.success, msg=result.error)
        self.assertIn(
          ("robot.move_pose", {"pose": plan.pregrasp.to_dict(), "speed": 0.2}),
          tool_runtime.calls,
        )
        self.assertIn(
          (
            "robot.move_pose",
            {"pose": plan.grasp.to_dict(), "speed": 0.2, "avoid_collisions": True},
          ),
          tool_runtime.calls,
        )
        self.assertTrue(
          any(stage["step"] == "move_pregrasp_cartesian" for stage in result.output["stages"])
        )
        self.assertTrue(
          any(stage["step"] == "move_grasp_cartesian" for stage in result.output["stages"])
        )

  def test_pick_skill_tolerates_open_gripper_failure_when_already_open(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name == "gripper.open":
          return ToolResult(
            tool=name,
            success=False,
            error="GRIPPER_FAILED: Gripper did not reach the target or detect contact.",
          )
        if name == "gripper.get_state":
          return ToolResult(tool=name, success=True, output={"state": {"opening": 0.0847}})
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={
          "object_id": "roller_01",
          "plan": plan.to_dict(),
          "close_opening": 0.02,
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertIn(("gripper.get_state", {}), tool_runtime.calls)

  def test_pick_skill_tolerates_open_gripper_failure_when_minimum_clearance_reached(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name == "gripper.open":
          return ToolResult(
            tool=name,
            success=False,
            error="GRIPPER_FAILED: Gripper did not reach the target or detect contact.",
          )
        if name == "gripper.get_state":
          return ToolResult(tool=name, success=True, output={"state": {"opening": 0.1068, "fault_code": 0}})
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={
          "object_id": "short_bolt_001",
          "plan": plan.to_dict(),
          "open_opening": 0.12,
          "open_min_opening": 0.105,
          "close_opening": 0.0,
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertIn(("gripper.get_state", {}), tool_runtime.calls)

  def test_pick_skill_rejects_open_code_3_when_feedback_is_below_minimum(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name == "gripper.open":
          return ToolResult(tool=name, success=False, error="GRIPPER_OPEN_3: 3")
        if name == "gripper.get_state":
          return ToolResult(
            tool=name,
            success=True,
            output={"state": {"opening": 0.0155, "status": 1, "status_label": "moving", "fault_code": 0}},
          )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={
          "object_id": "short_bolt_001",
          "plan": plan.to_dict(),
          "open_opening": 0.12,
          "open_min_opening": 0.105,
          "close_opening": 0.0,
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertFalse(result.success)
    self.assertEqual(result.output["failed_step"], "open_gripper")
    self.assertIn(("gripper.get_state", {}), tool_runtime.calls)
    self.assertNotIn(("robot.move_pose", {"pose": plan.approach.to_dict(), "speed": 0.2}), tool_runtime.calls)

  def test_ensure_observe_pose_tolerates_move_timeout_when_pose_is_reached(self) -> None:
    class StubClient:
      def __init__(self) -> None:
        self.state_calls = 0

      def get_state(self) -> RobotCommandResult:
        self.state_calls += 1
        position = [0.0, 0.0, 0.0] if self.state_calls == 1 else [-0.196740, -0.001120, 0.449024]
        return RobotCommandResult(
          success=True,
          state={"arm": {"pose": {
            "position": position,
            "orientation": [0.98824, 0.002022, -0.152897, 0.000599],
          }}},
        )

      def move_joints(self, joints: list[float], *, speed: float, wait: bool) -> RobotCommandResult:
        del joints, speed, wait
        return RobotCommandResult(
          success=False,
          error_code="MOVEJ_TIMEOUT",
          message="ROS service response timed out.",
        )

    result = RobotEnsureObservePoseTool(StubClient()).run(
      ToolCall(
        tool="robot.ensure_observe_pose",
        input={
          "joints": [0.00574105, -0.13940805, 1.25550997, -0.00015705, 1.71753371, 0.00137855],
          "pose": {
            "position": [-0.196744, -0.001111, 0.449013],
            "orientation": [0.98824, 0.002022, -0.152897, 0.000599],
          },
          "position_tolerance": 0.015,
          "speed": 1.2,
          "wait": True,
        },
        trace=TraceContext(),
      )
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertTrue(result.output["reached_after_motion_error"])

  def test_pick_skill_tolerates_close_timeout_when_gripper_state_is_held(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name == "gripper.close":
          return ToolResult(
            tool=name,
            success=False,
            error="MOTION_TIMEOUT: MOTION_TIMEOUT",
          )
        if name == "gripper.get_state":
          return ToolResult(
            tool=name,
            success=True,
            output={"state": {"opening": 0.0398, "grasped": True}},
          )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={
          "object_id": "block",
          "plan": plan.to_dict(),
          "close_opening": 0.032,
          "gripper_force": 1.0,
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertIn(("gripper.get_state", {}), tool_runtime.calls)

  def test_pick_skill_refuses_to_lift_when_close_failed_without_grasp(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name == "gripper.close":
          return ToolResult(tool=name, success=False, error="GRIPPER_CLOSE_3: 3")
        if name == "gripper.get_state":
          return ToolResult(
            tool=name,
            success=True,
            output={"state": {"opening": 0.018, "status": 1, "grasped": False}},
          )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={"object_id": "block", "plan": plan.to_dict(), "close_opening": 0.0},
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertFalse(result.success)
    self.assertEqual(result.output["failed_step"], "close_gripper")
    self.assertNotIn(
      ("robot.move_linear", {"pose": plan.lift.to_dict(), "speed": 0.2}),
      tool_runtime.calls,
    )

  def test_pick_skill_refuses_to_lift_when_successful_close_remains_moving_with_low_force(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name == "gripper.get_state":
          return ToolResult(
            tool=name,
            success=True,
            output={"state": {"opening": 0.0169, "force": 0.01, "status": 1, "status_label": "moving", "grasped": False}},
          )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={"object_id": "bolt", "plan": plan.to_dict(), "close_opening": 0.0, "require_grasp_confirmation": True},
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertFalse(result.success)
    self.assertEqual(result.output["failed_step"], "close_gripper")
    self.assertIn("non-zero object contact", result.error or "")
    self.assertNotIn(
      ("robot.move_linear", {"pose": plan.lift.to_dict(), "speed": 0.2}),
      tool_runtime.calls,
    )

  def test_pick_skill_allows_lift_when_nonzero_close_has_force_contact(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name == "gripper.get_state":
          return ToolResult(
            tool=name,
            success=True,
            output={"state": {"opening": 0.0094, "force": 0.529, "status": 1, "status_label": "moving", "grasped": False}},
          )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={"object_id": "bolt", "plan": plan.to_dict(), "close_opening": 0.0, "require_grasp_confirmation": True},
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertIn(
      ("robot.move_linear", {"pose": plan.lift.to_dict(), "speed": 0.2}),
      tool_runtime.calls,
    )

  def test_pick_skill_can_disable_move_pose_fallback_on_grasp_failure(self) -> None:
    trace = TraceContext()
    grasp = RobotPose(
      position=(0.42, 0.10, 0.32),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_top_down_pick_plan(grasp)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name == "robot.move_linear" and input_data.get("pose") == plan.grasp.to_dict():
          return ToolResult(tool=name, success=False, error="MOVE_LINEAR_TIMEOUT")
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPickSkill().run(
      call=Mock(
        input={
          "object_id": "short_bolt_001",
          "plan": plan.to_dict(),
          "close_opening": 0.0,
          "fallback_move_pose_on_grasp_failure": False,
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertFalse(result.success)
    self.assertIn(("robot.stop", {}), tool_runtime.calls)
    self.assertNotIn(("robot.move_pose", {"pose": plan.grasp.to_dict(), "speed": 0.2, "avoid_collisions": True}), tool_runtime.calls)

  def test_robot_tools_register_from_project_configuration(self) -> None:
    bundle = build_agent_from_config(ROOT / "configs" / "competition_eval.yaml")

    self.assertIn("robot.move_pose", bundle.tool_registry.names())
    self.assertIn("robot.plan_top_down_pick", bundle.tool_registry.names())
    self.assertIn("robot.plan_oriented_pick", bundle.tool_registry.names())
    self.assertIn("robot.plan_place", bundle.tool_registry.names())
    self.assertIn("gripper.close", bundle.tool_registry.names())
    self.assertIn("robot.pick", bundle.skill_registry.names())
    self.assertIn("robot.place", bundle.skill_registry.names())

  def test_place_skill_falls_back_to_move_pose_when_post_release_lift_fails(self) -> None:
    trace = TraceContext()
    place = RobotPose(
      position=(0.50, -0.20, 0.36),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_place_plan(place)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name == "robot.move_linear" and len([c for c in self.calls if c[0] == name]) == 2:
          return ToolResult(
            tool=name,
            success=False,
            error="INCOMPLETE_CARTESIAN_PATH: Cartesian path fraction 0.667 is below 0.980.",
          )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPlaceSkill().run(
      call=Mock(
        input={
          "object_id": "hex_nut_02",
          "target": "bin_cell_5",
          "plan": plan.to_dict(),
          "retreat_joints": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertEqual(
      result.output["completed_steps"],
      ["move_approach", "move_place", "open_gripper", "post_release_lift", "retreat_joints"],
    )
    linear_calls = [c for c in tool_runtime.calls if c[0] == "robot.move_linear"]
    # move_place succeeded, only the post_release_lift linear call failed.
    self.assertEqual(len(linear_calls), 2)
    fallback = [c for c in tool_runtime.calls if c[0] == "robot.move_pose"]
    # move_approach plus the post_release_lift joint-space fallback.
    self.assertEqual(len(fallback), 2)
    self.assertEqual(fallback[1][1]["pose"]["position"], linear_calls[1][1]["pose"]["position"])

  def test_place_skill_falls_back_to_lifted_retreat_when_retreat_joints_fail(self) -> None:
    trace = TraceContext()
    place = RobotPose(
      position=(0.50, -0.20, 0.36),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_place_plan(place)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name == "robot.move_joints":
          return ToolResult(
            tool=name,
            success=False,
            error="MOVEIT_-2: ACTION_ABORTED: MoveIt planning or execution failed.",
          )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPlaceSkill().run(
      call=Mock(
        input={
          "object_id": "roller_01",
          "target": "bin_cell_2",
          "plan": plan.to_dict(),
          "retreat_joints": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertEqual(
      result.output["completed_steps"],
      ["move_approach", "move_place", "open_gripper", "post_release_lift", "retreat_joints"],
    )
    # retreat_joints is the only move_joints call and it failed; the recovery
    # must go through the lifted retreat pose.
    self.assertEqual([c[0] for c in tool_runtime.calls if c[0] == "robot.move_joints"], ["robot.move_joints"])
    final_linear = tool_runtime.calls[-1]
    self.assertEqual(final_linear[0], "robot.move_linear")
    self.assertGreaterEqual(final_linear[1]["pose"]["position"][2], plan.place.position[2] + 0.06)

  def test_place_skill_falls_back_to_move_pose_when_place_descent_fails(self) -> None:
    trace = TraceContext()
    place = RobotPose(
      position=(0.50, -0.20, 0.36),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_place_plan(place)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        # Fail the descent (move_place) but let everything else succeed.
        if name == "robot.move_linear":
          return ToolResult(
            tool=name,
            success=False,
            error="INCOMPLETE_CARTESIAN_PATH: Cartesian path fraction 0.556 is below 0.980.",
          )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPlaceSkill().run(
      call=Mock(
        input={
          "object_id": "short_bolt_02",
          "target": "bin_cell_3",
          "plan": plan.to_dict(),
          "retreat_joints": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    self.assertTrue(result.success, msg=result.error)
    self.assertEqual(
      result.output["completed_steps"],
      ["move_approach", "move_place", "open_gripper", "post_release_lift", "retreat_joints"],
    )
    # Every linear motion failed, so each one must have completed through the
    # joint-space fallback: fallbacks[0] is the move_approach pose call and the
    # later ones mirror the failed linear targets (descent, then lifted retreat).
    fallbacks = [c for c in tool_runtime.calls if c[0] == "robot.move_pose"]
    self.assertEqual(len(fallbacks), 3)
    self.assertEqual(fallbacks[1][1]["pose"]["position"], list(plan.place.position))
    self.assertEqual(fallbacks[2][1]["pose"]["position"][2], max(plan.retreat.position[2], plan.place.position[2] + 0.06))

  def test_place_skill_tolerates_failed_post_release_retreat(self) -> None:
    trace = TraceContext()
    place = RobotPose(
      position=(0.50, -0.20, 0.36),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )
    plan = build_place_plan(place)

    class StubToolRuntime:
      def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.motion_count = 0

      def invoke(self, name: str, input_data: dict, trace_context: TraceContext) -> ToolResult:
        del trace_context
        self.calls.append((name, input_data))
        if name in {"robot.move_linear", "robot.move_pose", "robot.move_joints"}:
          self.motion_count += 1
          # Approach (pose) and descent (linear) succeed; everything after the
          # gripper opens — the lifted retreat and the joint retreat — fails.
          if self.motion_count > 2:
            return ToolResult(
              tool=name,
              success=False,
              error="MOVEIT_-2: ACTION_ABORTED: MoveIt planning or execution failed.",
            )
        return ToolResult(tool=name, success=True, output={"completed": True})

    tool_runtime = StubToolRuntime()
    result = RobotPlaceSkill().run(
      call=Mock(
        input={
          "object_id": "short_bolt_02",
          "target": "bin_cell_3",
          "plan": plan.to_dict(),
          "retreat_joints": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
        },
        trace=trace,
      ),
      context=SkillContext(tool_runtime=tool_runtime, logger=TaskLogger()),
    )

    # The descent and release completed, so the place must succeed even though
    # every post-release retreat motion failed.
    self.assertTrue(result.success, msg=result.error)
    self.assertTrue(result.output["placed"])
    self.assertEqual(
      result.output["completed_steps"],
      ["move_approach", "move_place", "open_gripper"],
    )
    self.assertTrue(result.output["tolerated_failures"])

  def test_place_skill_accepts_pre_approach_joints(self) -> None:
    client, runtime = _build_runtime()
    trace = TraceContext()
    place = RobotPose(
      position=(0.50, -0.20, 0.36),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )

    result = runtime.invoke(
      "robot.place",
      {
        "object_id": "roller_01",
        "target": "bin_2_3",
        "plan": build_place_plan(place).to_dict(),
        "pre_approach_joints": [0.2, 0.0, 0.0, 0.0, 0.0, 0.0],
      },
      trace,
    )

    self.assertTrue(result.success)
    self.assertEqual(
      result.output["completed_steps"],
      [
        "move_pre_approach_joints",
        "move_approach",
        "move_place",
        "open_gripper",
        "post_release_lift",
        "retreat",
      ],
    )
    state = client.get_state().state
    plan = build_place_plan(place)
    lifted_z = max(plan.retreat.position[2], plan.place.position[2] + 0.06)
    self.assertEqual(
      state["arm"]["pose"],
      RobotPose(
        position=(plan.retreat.position[0], plan.retreat.position[1], lifted_z),
        orientation=plan.retreat.orientation,
        frame_id=plan.retreat.frame_id,
      ).to_dict(),
    )
    self.assertEqual(state["arm"]["joints"], [0.2, 0.0, 0.0, 0.0, 0.0, 0.0])

  def test_http_backend_maps_pose_motion_to_bridge_request(self) -> None:
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = {
      "success": True,
      "error_code": "OK",
      "message": "Motion completed.",
      "state": {"arm": {"status": "idle"}},
    }
    session = Mock()
    session.request.return_value = response
    client = HttpRobotControlClient(
      "http://bridge:8765/",
      timeout_seconds=750.0,
      session=session,
    )
    pose = RobotPose(
      position=(0.4, 0.1, 0.3),
      orientation=(0.0, 1.0, 0.0, 0.0),
    )

    result = client.move_pose(pose, speed=0.3, linear=True, wait=True)

    self.assertTrue(result.success)
    session.request.assert_called_once_with(
      "POST",
      "http://bridge:8765/move-linear",
      json={
        "pose": pose.to_dict(),
        "speed": 0.3,
        "wait": True,
        "avoid_collisions": True,
      },
      timeout=750.0,
    )

  def test_http_motion_timeout_requests_safety_stop(self) -> None:
    session = Mock()
    session.request.side_effect = [
      requests.Timeout("motion timed out"),
      Mock(),
    ]
    client = HttpRobotControlClient(
      "http://bridge:8765",
      timeout_seconds=120.0,
      session=session,
    )

    result = client.move_joints(
      [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
      speed=0.2,
      wait=True,
    )

    self.assertFalse(result.success)
    self.assertEqual(result.error_code, "ROBOT_BRIDGE_TIMEOUT")
    self.assertEqual(session.request.call_count, 2)
    self.assertEqual(session.request.call_args_list[1].args, ("POST", "http://bridge:8765/stop"))
    self.assertEqual(session.request.call_args_list[1].kwargs["timeout"], 5.0)

  def test_atomic_robot_tools_share_one_backend_state(self) -> None:
    client = FakeRobotControlClient()
    registry = ToolRegistry()
    for tool in (
      RobotGetStateTool(client),
      RobotMoveJointsTool(client),
      RobotStopTool(client),
      GripperGetStateTool(client),
    ):
      registry.register(tool)
    runtime = ToolRuntime(
      registry,
      TaskLogger(),
      ContractValidator(ROOT / "contracts"),
    )
    trace = TraceContext()

    move = runtime.invoke(
      "robot.move_joints",
      {"joints": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]},
      trace,
    )
    state = runtime.invoke("robot.get_state", {}, trace)
    stop = runtime.invoke("robot.stop", {}, trace)
    gripper = runtime.invoke("gripper.get_state", {}, trace)

    self.assertTrue(move.success)
    self.assertEqual(
      state.output["state"]["arm"]["joints"],
      [0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
    )
    self.assertEqual(stop.output["state"]["arm"]["status"], "stopped")
    self.assertEqual(gripper.output["state"]["status"], "open")

  def test_planning_helpers_preserve_frame_and_orientation(self) -> None:
    pose = RobotPose(
      position=(0.4, 0.1, 0.2),
      orientation=(0.0, 0.0, 0.0, 1.0),
      frame_id="world",
    )

    pick = build_top_down_pick_plan(pose, approach_distance=0.2)
    place = build_place_plan(pose, clearance=0.1)

    self.assertEqual(pick.approach.position, (0.4, 0.1, 0.4))
    self.assertEqual(pick.approach.orientation, pose.orientation)
    self.assertEqual(place.retreat.frame_id, "world")

  def test_top_down_pick_and_place_planning_tools_emit_plans(self) -> None:
    registry = ToolRegistry()
    registry.register(RobotPlanTopDownPickTool())
    registry.register(RobotPlanPlaceTool())
    runtime = ToolRuntime(registry, TaskLogger(), ContractValidator(ROOT / "contracts"))
    trace = TraceContext()
    pose = {
      "position": [0.4, 0.1, 0.2],
      "orientation": [0.0, 0.0, 0.0, 1.0],
      "frame_id": "base_link",
    }

    pick = runtime.invoke(
      "robot.plan_top_down_pick",
      {"grasp_pose": pose, "approach_distance": 0.2},
      trace,
    )
    place = runtime.invoke(
      "robot.plan_place",
      {"place_pose": pose, "clearance": 0.1},
      trace,
    )

    self.assertTrue(pick.success)
    self.assertEqual(pick.output["plan"]["approach"]["position"], [0.4, 0.1, 0.4])
    self.assertTrue(place.success)
    self.assertEqual(place.output["plan"]["retreat"]["position"], [0.4, 0.1, 0.30000000000000004])

  def test_top_down_pick_tool_accepts_vision_pose_3d(self) -> None:
    registry = ToolRegistry()
    registry.register(RobotPlanTopDownPickTool())
    runtime = ToolRuntime(registry, TaskLogger(), ContractValidator(ROOT / "contracts"))

    result = runtime.invoke(
      "robot.plan_top_down_pick",
      {
        "pose_3d": [0.42, -0.13, 0.08, 0.0, 0.0, 1.57],
        "position_offset": [0.0, 0.0, 0.02],
      },
      TraceContext(),
    )

    self.assertTrue(result.success)
    self.assertEqual(result.output["grasp_pose"]["position"], [0.42, -0.13, 0.1])
    self.assertEqual(result.output["grasp_pose"]["orientation"], [0.0, 1.0, 0.0, 0.0])
    self.assertEqual(result.output["plan"]["pregrasp"]["position"], [0.42, -0.13, 0.13])

  def test_oriented_pick_planner_builds_plan_from_point_cloud(self) -> None:
    points = []
    for y in [index * 0.01 for index in range(-20, 21)]:
      radius = 0.03 if y >= 0 else 0.01
      points.extend(
        [
          [0.4 + radius, y, 0.2],
          [0.4 - radius, y, 0.2],
          [0.4, y, 0.2 + radius],
          [0.4, y, 0.2 - radius],
        ]
      )

    plan = build_oriented_pick_plan_from_points(points)

    self.assertGreater(plan.grasp.position[1], -0.01)
    self.assertEqual(plan.grasp.frame_id, "base_link")

    registry = ToolRegistry()
    registry.register(RobotPlanOrientedPickTool())
    runtime = ToolRuntime(registry, TaskLogger(), ContractValidator(ROOT / "contracts"))
    result = runtime.invoke("robot.plan_oriented_pick", {"points": points}, TraceContext())

    self.assertTrue(result.success)
    self.assertIn("plan", result.output)
    self.assertEqual(set(result.output["plan"]), {"approach", "pregrasp", "grasp", "lift"})
