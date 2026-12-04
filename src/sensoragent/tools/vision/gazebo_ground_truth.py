"""Simulation-only object localization using Gazebo's world-state poses."""

from __future__ import annotations

import json
import math
import subprocess
from collections.abc import Mapping, Sequence

from sensoragent.schemas import ToolCall, ToolResult, ToolSpec
from sensoragent.tools.vision.object_profile import object_profile


_SUPPORTED_RELATIONS = {
  "left",
  "right",
  "front",
  "back",
  "middle",
  "center",
  "nearest",
  "farthest",
}


def _normalize(value: str) -> str:
  return "".join(character for character in value.casefold() if character.isalnum())


def _vector3(value: object, field: str) -> tuple[float, float, float]:
  if not isinstance(value, Mapping):
    raise ValueError(f"{field} must be a pose mapping")
  result = tuple(float(value.get(axis, 0.0)) for axis in ("x", "y", "z"))
  if not all(math.isfinite(item) for item in result):
    raise ValueError(f"{field} must contain finite values")
  return result


def _rotation_matrix(orientation: object) -> tuple[tuple[float, ...], ...]:
  if not isinstance(orientation, Mapping):
    raise ValueError("orientation must be a pose mapping")
  x, y, z, w = (
    float(orientation.get(axis, default))
    for axis, default in (("x", 0.0), ("y", 0.0), ("z", 0.0), ("w", 1.0))
  )
  norm = math.sqrt(x * x + y * y + z * z + w * w)
  if norm <= 0.0 or not math.isfinite(norm):
    raise ValueError("orientation quaternion must be finite and non-zero")
  x, y, z, w = (component / norm for component in (x, y, z, w))
  return (
    (1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)),
    (2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)),
    (2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)),
  )


def _transform_to_base(
  world_position: tuple[float, float, float],
  base_world_position: tuple[float, float, float],
  base_world_rotation: tuple[tuple[float, ...], ...],
) -> tuple[float, float, float]:
  delta = tuple(world_position[index] - base_world_position[index] for index in range(3))
  return tuple(
    sum(base_world_rotation[row][column] * delta[row] for row in range(3))
    for column in range(3)
  )


class VisionGazeboGroundTruthDetectTool:
  """Locate named objects from Gazebo state; this is not visual perception."""

  spec = ToolSpec(
    name="vision.gazebo_ground_truth_detect",
    description=(
      "Simulation-only localization from Gazebo model names and world poses. "
      "This does not use or represent camera-based recognition."
    ),
    tags=("vision", "simulation", "ground-truth"),
    timeout_seconds=10.0,
  )

  def __init__(
    self,
    *,
    object_ontology: Mapping[str, object],
    world_name: str = "empty",
    ign_binary: str = "ign",
    timeout_seconds: float = 5.0,
    source_bounds_world: Mapping[str, Sequence[float]] | None = None,
    release_profiles: Mapping[str, Mapping[str, object]] | None = None,
    camera_to_base: Sequence[Sequence[float]] | None = None,
    image_size: Sequence[int] = (848, 480),
    horizontal_fov: float = 1.047,
    spatial_tolerance_px: float = 8.0,
  ) -> None:
    if not world_name or not ign_binary:
      raise ValueError("world_name and ign_binary must not be empty")
    if timeout_seconds <= 0.0:
      raise ValueError("timeout_seconds must be greater than zero")
    if len(image_size) != 2 or any(int(value) <= 0 for value in image_size):
      raise ValueError("image_size must contain positive width and height")
    if not 0.0 < horizontal_fov < math.pi:
      raise ValueError("horizontal_fov must be between zero and pi")
    if spatial_tolerance_px < 0.0:
      raise ValueError("spatial_tolerance_px must be non-negative")
    self._world_name = world_name
    self._ign_binary = ign_binary
    self._timeout_seconds = float(timeout_seconds)
    self._object_classes: dict[str, tuple[str, str, tuple[str, ...]]] = {}
    for class_name, raw_spec in object_ontology.items():
      if not isinstance(raw_spec, Mapping):
        continue
      instance_ids = raw_spec.get("instance_ids", ())
      if not isinstance(instance_ids, Sequence) or isinstance(instance_ids, str):
        continue
      aliases = [class_name, str(raw_spec.get("display_name", ""))]
      for key in ("aliases", "vision_queries"):
        values = raw_spec.get(key, ())
        if isinstance(values, Sequence) and not isinstance(values, str):
          aliases.extend(str(value) for value in values)
      for instance_id in instance_ids:
        if isinstance(instance_id, str) and instance_id:
          self._object_classes[instance_id] = (
            class_name,
            str(raw_spec.get("display_name", class_name)),
            tuple(alias for alias in aliases if alias),
          )
    if not self._object_classes:
      raise ValueError("object_ontology must define object instance_ids")

    self._source_bounds_world = self._normalize_bounds(source_bounds_world)
    self._release_profiles = dict(release_profiles or {})
    self._camera_to_base = self._normalize_transform(camera_to_base)
    self._image_width = int(image_size[0])
    self._image_height = int(image_size[1])
    self._horizontal_fov = float(horizontal_fov)
    self._spatial_tolerance_px = float(spatial_tolerance_px)

  @staticmethod
  def _normalize_bounds(
    bounds: Mapping[str, Sequence[float]] | None,
  ) -> dict[str, tuple[float, float]]:
    normalized: dict[str, tuple[float, float]] = {}
    for axis, limits in (bounds or {}).items():
      if axis not in {"x", "y", "z"} or len(limits) != 2:
        raise ValueError("source_bounds_world must contain x/y/z two-value ranges")
      lower, upper = float(limits[0]), float(limits[1])
      if not math.isfinite(lower) or not math.isfinite(upper) or lower > upper:
        raise ValueError(f"source_bounds_world.{axis} must be a finite increasing range")
      normalized[axis] = (lower, upper)
    return normalized

  @staticmethod
  def _normalize_transform(
    transform: Sequence[Sequence[float]] | None,
  ) -> tuple[tuple[float, ...], ...] | None:
    if transform is None:
      return None
    if len(transform) != 4 or any(len(row) != 4 for row in transform):
      raise ValueError("camera_to_base must be a 4x4 matrix")
    matrix = tuple(tuple(float(value) for value in row) for row in transform)
    if not all(math.isfinite(value) for row in matrix for value in row):
      raise ValueError("camera_to_base must contain finite values")
    return matrix

  def _read_world_poses(self) -> list[dict]:
    topic = f"/world/{self._world_name}/pose/info"
    try:
      response = subprocess.run(
        [
          self._ign_binary,
          "topic",
          "-e",
          "-n",
          "1",
          "--json-output",
          "-t",
          topic,
        ],
        capture_output=True,
        check=False,
        text=True,
        timeout=self._timeout_seconds,
      )
    except FileNotFoundError as exc:
      raise RuntimeError(f"Gazebo executable not found: {self._ign_binary}") from exc
    except subprocess.TimeoutExpired as exc:
      raise RuntimeError(f"Timed out reading Gazebo poses from {topic}") from exc
    if response.returncode != 0:
      detail = response.stderr.strip() or f"exit code {response.returncode}"
      raise RuntimeError(f"Could not read Gazebo poses from {topic}: {detail}")
    try:
      message = json.loads(response.stdout)
    except json.JSONDecodeError as exc:
      raise RuntimeError(f"Gazebo returned invalid JSON on {topic}") from exc
    poses = message.get("pose") if isinstance(message, dict) else None
    if not isinstance(poses, list):
      raise RuntimeError(f"Gazebo pose message has no pose list on {topic}")
    return poses

  def _class_for_query(self, query: str) -> tuple[str, str, set[str]] | None:
    normalized_query = _normalize(query)
    matches: list[tuple[int, str, str, set[str]]] = []
    classes: dict[str, tuple[str, set[str]]] = {}
    for class_name, display_name, aliases in self._object_classes.values():
      normalized_aliases = {
        _normalize(alias) for alias in (class_name, display_name, *aliases) if alias
      }
      classes[class_name] = (display_name, normalized_aliases)
    for class_name, (display_name, aliases) in classes.items():
      if any(
        normalized_query == alias
        or (len(normalized_query) >= 3 and normalized_query in alias)
        or (len(alias) >= 3 and alias in normalized_query)
        for alias in aliases
      ):
        matches.append((max(map(len, aliases)), class_name, display_name, aliases))
    if not matches:
      return None
    _, class_name, display_name, aliases = max(
      matches,
      key=lambda match: (match[0], match[1]),
    )
    return class_name, display_name, aliases

  def _within_source_bounds(self, position: tuple[float, float, float]) -> bool:
    for index, axis in enumerate(("x", "y", "z")):
      bounds = self._source_bounds_world.get(axis)
      if bounds is not None and not bounds[0] <= position[index] <= bounds[1]:
        return False
    return True

  def _pixel_center(
    self,
    position_base: tuple[float, float, float],
  ) -> tuple[float, float] | None:
    if self._camera_to_base is None:
      return None
    rotation = tuple(tuple(self._camera_to_base[row][column] for column in range(3)) for row in range(3))
    translation = tuple(self._camera_to_base[row][3] for row in range(3))
    delta = tuple(position_base[index] - translation[index] for index in range(3))
    camera = tuple(
      sum(rotation[row][column] * delta[row] for row in range(3))
      for column in range(3)
    )
    if camera[2] <= 0.0:
      return None
    focal = self._image_width / (2.0 * math.tan(self._horizontal_fov / 2.0))
    return (
      focal * camera[0] / camera[2] + self._image_width / 2.0,
      focal * camera[1] / camera[2] + self._image_height / 2.0,
    )

  def _select_candidate(
    self,
    candidates: list[dict],
    spatial: object,
  ) -> tuple[dict | None, str | None]:
    if not isinstance(spatial, dict):
      if len(candidates) == 1:
        return candidates[0], None
      return None, "INSTANCE_AMBIGUOUS: specify a spatial selector for this object class"
    relation = str(spatial.get("relation", "")).strip().casefold()
    if relation not in _SUPPORTED_RELATIONS:
      return None, f"SPATIAL_RELATION_UNSUPPORTED: {relation or 'empty'}"
    try:
      ordinal = int(spatial.get("ordinal", 1) or 1)
    except (TypeError, ValueError):
      return None, "INVALID_SELECTOR: ordinal must be a positive integer"
    if ordinal < 1:
      return None, "INVALID_SELECTOR: ordinal must be a positive integer"
    if relation in {"nearest", "farthest"}:
      candidates.sort(
        key=lambda item: math.hypot(
          item["position_base"][0],
          item["position_base"][1],
        ),
        reverse=relation == "farthest",
      )
    elif relation in {"middle", "center"}:
      if ordinal != 1:
        return None, "INVALID_SELECTOR: middle/center supports ordinal 1 only"
      candidates = [item for item in candidates if item["center_px"] is not None]
      candidates.sort(key=lambda item: item["center_px"][0])
      if not candidates:
        return None, "SPATIAL_SELECTION_FAILED: camera projection unavailable"
      return candidates[(len(candidates) - 1) // 2], None
    else:
      axis = 0 if relation in {"left", "right"} else 1
      candidates = [item for item in candidates if item["center_px"] is not None]
      candidates.sort(
        key=lambda item: item["center_px"][axis],
        reverse=relation in {"right", "back"},
      )
      if not candidates:
        return None, "SPATIAL_SELECTION_FAILED: camera projection unavailable"
      if (
        ordinal == 1
        and len(candidates) > 1
        and abs(
          candidates[0]["center_px"][axis] - candidates[1]["center_px"][axis]
        ) <= self._spatial_tolerance_px
      ):
        return None, "INSTANCE_AMBIGUOUS: selected objects are too close in the image"
    if ordinal > len(candidates):
      return None, f"INSTANCE_AMBIGUOUS: selector ordinal {ordinal} exceeds {len(candidates)} candidates"
    return candidates[ordinal - 1], None

  @staticmethod
  def _failure(query: str, error: str) -> ToolResult:
    return ToolResult(
      tool=VisionGazeboGroundTruthDetectTool.spec.name,
      success=False,
      output={
        "found": False,
        "label": query,
        "confidence": 0.0,
        "source": "gazebo_ground_truth",
        "simulation_only": True,
      },
      error=error,
    )

  def run(self, call: ToolCall) -> ToolResult:
    query = call.input.get("query")
    if not isinstance(query, str) or not query.strip():
      return self._failure(str(query or ""), "INVALID_QUERY: query must not be empty")
    query = query.strip()
    class_match = self._class_for_query(query)
    if class_match is None:
      return self._failure(query, f"OBJECT_NOT_FOUND: unsupported Gazebo object query '{query}'")
    class_name, display_name, _ = class_match
    try:
      poses = self._read_world_poses()
    except RuntimeError as exc:
      return self._failure(query, f"GAZEBO_POSE_UNAVAILABLE: {exc}")

    base_pose = next(
      (
        pose
        for pose in poses
        if isinstance(pose, dict) and pose.get("name") == "base_link"
      ),
      None,
    )
    if base_pose is None:
      return self._failure(query, "GAZEBO_POSE_UNAVAILABLE: base_link pose is missing")
    try:
      base_world_position = _vector3(base_pose.get("position"), "base_link.position")
      base_world_rotation = _rotation_matrix(base_pose.get("orientation"))
    except (TypeError, ValueError) as exc:
      return self._failure(query, f"GAZEBO_POSE_INVALID: {exc}")

    exact_model_id = query if query in self._object_classes else None
    model_names = (
      {exact_model_id}
      if exact_model_id is not None
      else {
        model_name
        for model_name, (model_class, _, _) in self._object_classes.items()
        if model_class == class_name
      }
    )
    candidates = []
    for pose in poses:
      if not isinstance(pose, dict) or pose.get("name") not in model_names:
        continue
      try:
        position_world = _vector3(pose.get("position"), f"{pose['name']}.position")
        orientation = pose.get("orientation", {})
        if exact_model_id is None and not self._within_source_bounds(position_world):
          continue
        position_base = _transform_to_base(
          position_world,
          base_world_position,
          base_world_rotation,
        )
      except (TypeError, ValueError) as exc:
        return self._failure(query, f"GAZEBO_POSE_INVALID: {exc}")
      candidates.append(
        {
          "object_id": pose["name"],
          "label": display_name,
          "position_world": list(position_world),
          "position_base": list(position_base),
          "pose_3d": [*position_base, 0.0, 0.0, 0.0],
          "center_px": self._pixel_center(position_base),
          "orientation_world": dict(orientation) if isinstance(orientation, Mapping) else {},
        }
      )
    if not candidates:
      return self._failure(
        query,
        f"OBJECT_NOT_FOUND: no {class_name} instance remains in the Gazebo source region",
      )

    candidate, selection_error = self._select_candidate(
      candidates,
      call.input.get("spatial_constraint"),
    )
    if selection_error is not None or candidate is None:
      return self._failure(query, selection_error or "OBJECT_NOT_FOUND")
    center_px = candidate["center_px"]
    output = {
      **candidate,
      "found": True,
      "confidence": 1.0,
      "source": "gazebo_ground_truth",
      "simulation_only": True,
      **object_profile(self._release_profiles, candidate["object_id"]),
    }
    if center_px is None:
      output.pop("center_px")
    else:
      output["center_px"] = list(center_px)
    if isinstance(call.input.get("spatial_constraint"), dict):
      output["spatial_constraint"] = call.input["spatial_constraint"]
    return ToolResult(
      tool=self.spec.name,
      success=True,
      output=output,
    )
