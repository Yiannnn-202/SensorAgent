"""Tests for simulation-only Gazebo ground-truth localization."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from subprocess import CompletedProcess
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
  sys.path.insert(0, str(SRC))

from sensoragent.contracts import ContractValidator
from sensoragent.schemas import ToolCall, TraceContext
from sensoragent.tools.vision.gazebo_ground_truth import VisionGazeboGroundTruthDetectTool
from sensoragent.workflows.decision_trees.industrial import (
  build_industrial_recovery_pick_place_tree,
)


ONTOLOGY = {
  "roller": {
    "display_name": "滚轮",
    "aliases": ["滚柱"],
    "vision_queries": ["industrial metal roller"],
    "instance_ids": ["metal_roller_01", "metal_roller_02", "metal_roller_03"],
  },
  "hex_nut": {
    "display_name": "六角螺母",
    "aliases": ["螺母", "hex nut"],
    "instance_ids": ["metal_hex_nut_01"],
  },
}


def _pose(name: str, x: float, y: float, z: float) -> dict:
  return {
    "name": name,
    "position": {"x": x, "y": y, "z": z},
    "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
  }


def _tool() -> VisionGazeboGroundTruthDetectTool:
  return VisionGazeboGroundTruthDetectTool(
    object_ontology=ONTOLOGY,
    release_profiles={
      "default": {"grasp_orientation": [0.0, 1.0, 0.0, 0.0]},
      "metal_roller_02": {
        "grasp_orientation": [0.70710678, 0.70710678, 0.0, 0.0],
        "pick_opening": 0.05,
        "pick_descent_speed": 0.25,
        "grasp_opening": 0.032,
        "opening": 0.063,
        "pick_offset_z": 0.04,
      },
    },
    source_bounds_world={
      "x": [0.1, 0.42],
      "y": [-0.32, 0.02],
      "z": [0.28, 0.4],
    },
    camera_to_base=[
      [1.0, 0.0, 0.0, 0.0],
      [0.0, 1.0, 0.0, 0.0],
      [0.0, 0.0, 1.0, 0.0],
      [0.0, 0.0, 0.0, 1.0],
    ],
  )


def _invoke(tool: VisionGazeboGroundTruthDetectTool, input_data: dict):
  return tool.run(
    ToolCall(
      tool=tool.spec.name,
      input=input_data,
      trace=TraceContext(),
    )
  )


class VisionGazeboGroundTruthDetectToolTest(TestCase):
  def setUp(self) -> None:
    self.poses = {
      "pose": [
        _pose("base_link", 0.0, 0.0, 0.0),
        _pose("metal_roller_01", 0.30, -0.10, 0.32),
        _pose("metal_roller_02", 0.20, -0.10, 0.32),
        _pose("metal_roller_03", 0.30, 0.20, 0.32),
        _pose("metal_hex_nut_01", 0.25, -0.15, 0.31),
      ]
    }
    self.process = CompletedProcess(
      args=["ign", "topic"],
      returncode=0,
      stdout=json.dumps(self.poses),
      stderr="",
    )

  @patch("sensoragent.tools.vision.gazebo_ground_truth.subprocess.run")
  def test_selects_live_pose_and_spatial_candidate(self, run_topic) -> None:
    run_topic.return_value = self.process
    tool = _tool()

    result = _invoke(
      tool,
      {"query": "industrial metal roller", "spatial_constraint": {"relation": "left"}},
    )

    self.assertTrue(result.success)
    self.assertEqual(result.output["object_id"], "metal_roller_02")
    self.assertEqual(result.output["position_base"], [0.2, -0.1, 0.32])
    self.assertEqual(result.output["source"], "gazebo_ground_truth")
    self.assertTrue(result.output["simulation_only"])
    self.assertEqual(
      result.output["grasp_orientation"],
      [0.70710678, 0.70710678, 0.0, 0.0],
    )
    self.assertEqual(result.output["release_opening"], 0.063)
    self.assertEqual(result.output["pick_opening"], 0.05)
    self.assertEqual(result.output["pick_descent_speed"], 0.25)
    self.assertEqual(result.output["pick_offset_z"], 0.04)
    ContractValidator(ROOT / "contracts").validate_tool_output(tool.spec.name, result.output)
    self.assertIn("/world/empty/pose/info", run_topic.call_args.args[0])

  @patch("sensoragent.tools.vision.gazebo_ground_truth.subprocess.run")
  def test_requires_selector_when_multiple_instances_remain(self, run_topic) -> None:
    run_topic.return_value = self.process

    result = _invoke(_tool(), {"query": "roller"})

    self.assertFalse(result.success)
    self.assertIn("INSTANCE_AMBIGUOUS", result.error)
    ContractValidator(ROOT / "contracts").validate_tool_output(
      "vision.gazebo_ground_truth_detect",
      result.output,
    )

  @patch("sensoragent.tools.vision.gazebo_ground_truth.subprocess.run")
  def test_transforms_world_pose_into_rotated_base_frame(self, run_topic) -> None:
    rotated = dict(self.poses)
    rotated["pose"] = [
      _pose("base_link", 0.0, 0.0, 0.18)
      | {
        "orientation": {
          "x": 0.0,
          "y": 0.0,
          "z": 1.0,
          "w": 0.0,
        }
      },
      _pose("metal_roller_01", 0.30, -0.10, 0.32),
    ]
    run_topic.return_value = CompletedProcess(
      args=["ign", "topic"],
      returncode=0,
      stdout=json.dumps(rotated),
      stderr="",
    )

    result = _invoke(_tool(), {"query": "roller"})

    self.assertTrue(result.success)
    self.assertAlmostEqual(result.output["position_base"][0], -0.30)
    self.assertAlmostEqual(result.output["position_base"][1], 0.10)
    self.assertAlmostEqual(result.output["position_base"][2], 0.14)

  @patch("sensoragent.tools.vision.gazebo_ground_truth.subprocess.run")
  def test_exact_model_query_includes_objects_outside_source_region(self, run_topic) -> None:
    in_bin = {
      "pose": [
        _pose("base_link", 0.0, 0.0, 0.18)
        | {
          "orientation": {
            "x": 0.0,
            "y": 0.0,
            "z": 1.0,
            "w": 0.0,
          }
        },
        _pose("metal_roller_03", 0.15, 0.13, 0.33),
      ]
    }
    run_topic.return_value = CompletedProcess(
      args=["ign", "topic"],
      returncode=0,
      stdout=json.dumps(in_bin),
      stderr="",
    )

    result = _invoke(_tool(), {"query": "metal_roller_03"})

    self.assertTrue(result.success)
    self.assertEqual(result.output["object_id"], "metal_roller_03")
    self.assertAlmostEqual(result.output["position_base"][0], -0.15)
    self.assertAlmostEqual(result.output["position_base"][1], -0.13)

  @patch("sensoragent.tools.vision.gazebo_ground_truth.subprocess.run")
  def test_reports_gazebo_read_errors(self, run_topic) -> None:
    run_topic.return_value = CompletedProcess(
      args=["ign", "topic"],
      returncode=1,
      stdout="",
      stderr="world unavailable",
    )

    result = _invoke(_tool(), {"query": "roller", "spatial_constraint": {"relation": "left"}})

    self.assertFalse(result.success)
    self.assertIn("GAZEBO_POSE_UNAVAILABLE", result.error)
    self.assertIn("world unavailable", result.error)

  def test_ground_truth_workflow_verifies_the_live_placed_model_pose(self) -> None:
    tree = build_industrial_recovery_pick_place_tree(
      detect_tool="vision.gazebo_ground_truth_detect",
      spatial_constraint_input=True,
    )
    nodes = {node.name: node for node in tree.nodes}

    self.assertEqual(
      nodes["redetect_post_place"].input["query"],
      "{{ object.object_id }}",
    )
    self.assertEqual(
      nodes["verify_object_in_bin"].input["object_pose"],
      "{{ observed_object }}",
    )
    self.assertEqual(nodes["verify_object_in_bin"].input["axis_tolerance_xy"], 0.025)
    self.assertEqual(
      nodes["plan_pick"].input["orientation"],
      "{{ object.grasp_orientation }}",
    )
    self.assertEqual(
      nodes["plan_pick"].input["position_offset"],
      [0.0, 0.0, "{{ object.pick_offset_z }}"],
    )
    self.assertEqual(
      nodes["pick"].input["close_opening"],
      "{{ object.grasp_opening }}",
    )
    self.assertEqual(nodes["pick"].input["open_opening"], "{{ object.pick_opening }}")
    self.assertEqual(nodes["pick"].input["descent_speed"], "{{ object.pick_descent_speed }}")
    self.assertEqual(
      nodes["redetect_post_grasp"].input["query"],
      "{{ object.object_id }}",
    )
    self.assertEqual(
      nodes["verify_object_lifted"].input["before_pose"],
      "{{ object.pose_3d }}",
    )
    self.assertEqual(
      nodes["verify_object_lifted"].input["after_pose"],
      "{{ lifted_object.pose_3d }}",
    )
    self.assertEqual(
      nodes["verify_recovered_object_lifted"].input["after_pose"],
      "{{ recovered_lifted_object.pose_3d }}",
    )
    self.assertEqual(
      nodes["recover_pick_at_pose"].input["orientation"],
      "{{ object.grasp_orientation }}",
    )
    self.assertEqual(
      nodes["recover_pick_at_pose"].input["position_offset"],
      [0.0, 0.0, "{{ object.pick_offset_z }}"],
    )
    self.assertEqual(nodes["is_pick_exec_failed"].on_success, "recover_redetect")
    self.assertEqual(
      nodes["recover_pick_at_pose"].on_success,
      "redetect_recovered_post_grasp",
    )
    self.assertEqual(
      nodes["redetect_recovered_post_grasp"].input["query"],
      "{{ object.object_id }}",
    )
    self.assertEqual(
      nodes["verify_recovered_object_lifted"].input["before_pose"],
      "{{ recovered_observed_pose }}",
    )
    self.assertEqual(
      nodes["verify_recovered_object_lifted"].input["after_pose"],
      "{{ recovered_lifted_object.pose_3d }}",
    )
    self.assertEqual(
      nodes["place_open_gripper"].input["opening"],
      "{{ object.release_opening }}",
    )
