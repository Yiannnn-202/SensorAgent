"""Resolve configured grasp and release settings for a detected object."""

from __future__ import annotations

from collections.abc import Mapping


DEFAULT_GRASP_ORIENTATION = [0.0, 1.0, 0.0, 0.0]


def object_profile(
  release_profiles: Mapping[str, Mapping[str, object]],
  label: str,
) -> dict[str, object]:
  """Return normalized motion settings for an object label."""

  profile = {
    **release_profiles.get("default", {}),
    **release_profiles.get(label, {}),
  }
  result: dict[str, object] = {
    "release_opening": _profile_float(profile, "opening", 0.0848),
    "pick_opening": _profile_float(profile, "pick_opening", 0.0848),
    "grasp_opening": _profile_float(profile, "grasp_opening", 0.032),
    "pick_descent_speed": _profile_float(profile, "pick_descent_speed", 1.2),
    "release_z": _profile_float(profile, "place_z", 0.25),
    "pick_offset_z": _profile_float(profile, "pick_offset_z", 0.04),
    "grasp_orientation": _profile_orientation(profile),
  }
  return result


def _profile_float(profile: Mapping[str, object], key: str, default: float) -> float:
  value = profile.get(key, default)
  if not isinstance(value, (int, float)) or isinstance(value, bool):
    raise ValueError(f"release_profiles.{key} must be numeric")
  return float(value)


def _profile_orientation(profile: Mapping[str, object]) -> list[float]:
  value = profile.get("grasp_orientation", DEFAULT_GRASP_ORIENTATION)
  if (
    not isinstance(value, (list, tuple))
    or len(value) != 4
    or not all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in value)
  ):
    raise ValueError("release_profiles.grasp_orientation must contain four numbers")
  return [float(item) for item in value]


