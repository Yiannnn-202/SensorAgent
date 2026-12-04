"""Tests for the strict Grounding DINO + SAM 2 Tool adapter."""

from __future__ import annotations

from pathlib import Path

from sensoragent.agent import build_agent_from_config
from sensoragent.contracts import ContractValidator
from sensoragent.schemas import ToolCall, TraceContext
from sensoragent.tools.vision import (
  VisionDetection,
  VisionGroundedSam2Tool,
  VisionInferenceOptions,
)


ROOT = Path(__file__).resolve().parents[2]


class _BoxDetector:
  def detect(
    self,
    *,
    query: str,
    image_path: str | None,
    depth_path: str | None,
    options: VisionInferenceOptions,
  ) -> VisionDetection:
    del image_path, depth_path, options
    return VisionDetection(
      found=True,
      label=query,
      confidence=0.9,
      bbox_2d=[1.0, 1.0, 5.0, 5.0],
      source="fake_grounding_dino",
    )

  def detect_all(
    self,
    *,
    query: str,
    image_path: str | None,
    depth_path: str | None,
    options: VisionInferenceOptions,
  ) -> list[VisionDetection]:
    return [
      self.detect(
        query=query,
        image_path=image_path,
        depth_path=depth_path,
        options=options,
      )
    ]


class _SceneDetector:
  def detect_all(self, **kwargs) -> list[VisionDetection]:
    del kwargs
    return [
      VisionDetection(
        found=True,
        label="red block",
        confidence=0.95,
        bbox_2d=[80.0, 1.0, 95.0, 16.0],
        source="fake_grounding_dino",
      ),
      VisionDetection(
        found=True,
        label="red block",
        confidence=0.70,
        bbox_2d=[10.0, 10.0, 30.0, 30.0],
        source="fake_grounding_dino",
      ),
    ]

  def detect(self, **kwargs) -> VisionDetection:
    return self.detect_all(**kwargs)[0]


class _MaskRefiner:
  def segment(self, *, image_path: str, bbox_2d, device: str | None):
    del image_path, bbox_2d, device
    return [[[1.0, 1.0], [5.0, 1.0], [5.0, 5.0], [1.0, 5.0]]]


class _RecordingBoxDetector(_BoxDetector):
  def __init__(self) -> None:
    self.image_paths: list[str | None] = []

  def detect(
    self,
    *,
    query: str,
    image_path: str | None,
    depth_path: str | None,
    options: VisionInferenceOptions,
  ) -> VisionDetection:
    self.image_paths.append(image_path)
    return super().detect(
      query=query,
      image_path=image_path,
      depth_path=depth_path,
      options=options,
    )


class _RecordingMaskRefiner(_MaskRefiner):
  def __init__(self) -> None:
    self.image_paths: list[str] = []

  def segment(self, *, image_path: str, bbox_2d, device: str | None):
    self.image_paths.append(image_path)
    return super().segment(image_path=image_path, bbox_2d=bbox_2d, device=device)


class _EmptyMaskRefiner:
  def segment(self, *, image_path: str, bbox_2d, device: str | None):
    del image_path, bbox_2d, device
    return []


class _NotFoundDetector:
  def detect(
    self,
    *,
    query: str,
    image_path: str | None,
    depth_path: str | None,
    options: VisionInferenceOptions,
  ) -> VisionDetection:
    del image_path, depth_path, options
    return VisionDetection(
      found=False,
      label=query,
      confidence=0.0,
      source="fake_grounding_dino",
    )


def _call(**input_data: object) -> ToolCall:
  return ToolCall(
    tool="vision.grounded_sam2",
    input={"query": "red block", "image_path": "frame.jpg", **input_data},
    trace=TraceContext(),
  )


def test_grounded_sam2_requires_and_returns_a_real_mask() -> None:
  tool = VisionGroundedSam2Tool(
    detector=_BoxDetector(),
    mask_refiner=_MaskRefiner(),
  )

  result = tool.run(_call(refine_masks=False, require_masks=False))

  assert result.success
  assert result.tool == "vision.grounded_sam2"
  assert result.output["bbox_2d"] == [1.0, 1.0, 5.0, 5.0]
  assert result.output["mask_polygons"]
  assert result.output["mask_area_px"] == 16.0
  ContractValidator(ROOT / "contracts").validate_tool_output(
    "vision.grounded_sam2", result.output
  )


def test_grounded_sam2_uses_png_for_sam_when_detector_input_is_npy(
  tmp_path: Path,
) -> None:
  npy_path = tmp_path / "rgb.npy"
  png_path = tmp_path / "rgb.png"
  npy_path.touch()
  png_path.touch()
  detector = _RecordingBoxDetector()
  mask_refiner = _RecordingMaskRefiner()
  tool = VisionGroundedSam2Tool(
    detector=detector,
    mask_refiner=mask_refiner,
  )

  result = tool.run(_call(image_path=str(npy_path)))

  assert result.success
  assert detector.image_paths == [str(npy_path)]
  assert mask_refiner.image_paths == [str(png_path)]


def test_grounded_sam2_fails_instead_of_falling_back_to_a_box() -> None:
  tool = VisionGroundedSam2Tool(
    detector=_BoxDetector(),
    mask_refiner=_EmptyMaskRefiner(),
  )

  result = tool.run(_call())

  assert not result.success
  assert result.tool == "vision.grounded_sam2"
  assert "VISION_BACKEND_ERROR" in (result.error or "")
  assert "returned no mask" in (result.error or "")


def test_grounded_sam2_not_found_output_matches_contract() -> None:
  tool = VisionGroundedSam2Tool(
    detector=_NotFoundDetector(),
    mask_refiner=_EmptyMaskRefiner(),
  )

  result = tool.run(_call())

  assert not result.success
  assert result.error == "OBJECT_NOT_FOUND"
  assert result.output == {
    "found": False,
    "label": "red block",
    "confidence": 0.0,
    "source": "fake_grounding_dino",
  }
  ContractValidator(ROOT / "contracts").validate_tool_output(
    "vision.grounded_sam2", result.output
  )


def test_grounded_sam2_config_registers_without_loading_models() -> None:
  bundle = build_agent_from_config(ROOT / "configs" / "vision_grounded_sam2.yaml")

  assert bundle.tool_registry.names() == ["vision.grounded_sam2"]


def test_grounded_sam2_refines_the_scene_aware_winner() -> None:
  tool = VisionGroundedSam2Tool(
    detector=_SceneDetector(),
    mask_refiner=_MaskRefiner(),
  )

  result = tool.run(
    _call(
      candidate_policy="scene_aware",
      scene_profile={"workspace_roi": [0.0, 0.0, 50.0, 50.0]},
    )
  )

  assert result.success
  assert result.output["bbox_2d"] == [10.0, 10.0, 30.0, 30.0]
  assert result.output["candidate_policy"] == "scene_aware"
  assert result.output["mask_polygons"]
