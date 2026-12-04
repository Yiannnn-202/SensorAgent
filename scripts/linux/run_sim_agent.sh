#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONFIG="${ROOT}/configs/competition_sim.yaml"
MODE="text"
EXECUTE="true"
START_STACK="true"
EXTRA_ARGS=()
PYTHON_BIN="${SENSORAGENT_PYTHON:-python3}"
BRIDGE_WAIT_SECONDS="${SENSORAGENT_SIM_BRIDGE_WAIT:-180}"
READY_WAIT_SECONDS="${SENSORAGENT_SIM_READY_WAIT:-180}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      MODE="$2"
      shift 2
      ;;
    --config)
      CONFIG="$2"
      shift 2
      ;;
    --dry-run|--no-execute)
      EXECUTE="false"
      shift
      ;;
    --no-start-stack)
      START_STACK="false"
      shift
      ;;
    --bridge-wait)
      BRIDGE_WAIT_SECONDS="$2"
      shift 2
      ;;
    --ready-wait)
      READY_WAIT_SECONDS="$2"
      shift 2
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

SIM_PID=""
cleanup() {
  if [[ -n "${SIM_PID}" ]] && kill -0 "${SIM_PID}" >/dev/null 2>&1; then
    kill "${SIM_PID}" >/dev/null 2>&1 || true
    wait "${SIM_PID}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT INT TERM

cd "${ROOT}"
if [[ "${START_STACK}" == "true" && "${EXECUTE}" == "true" ]]; then
  if [[ ! -f "/opt/ros/${ROS_DISTRO:-humble}/setup.bash" ]]; then
    echo "[SensorAgent] ROS 2 Humble is not installed or not available in this environment." >&2
    echo "[SensorAgent] Run: bash scripts/linux/prepare_rm65_b_sim.sh" >&2
    exit 1
  fi
  if [[ ! -f "${ROOT}/ros2_ws/install/setup.bash" ]]; then
    echo "[SensorAgent] The ROS 2 workspace is not built." >&2
    echo "[SensorAgent] Run: bash scripts/linux/prepare_rm65_b_sim.sh" >&2
    exit 1
  fi
  echo "[SensorAgent] Starting Gazebo/MoveIt simulation stack..."
  bash "${ROOT}/scripts/linux/run_industrial_sorting_metal_sim.sh" &
  SIM_PID="$!"
fi

SESSION_ARGS=(
  "${ROOT}/scripts/linux/run_competition_sorting_session.py"
  --backend sim
  --config "${CONFIG}"
  --mode "${MODE}"
)
if [[ "${EXECUTE}" == "true" ]]; then
  SESSION_ARGS+=(--execute)
fi
SESSION_ARGS+=(
  --bridge-wait-seconds "${BRIDGE_WAIT_SECONDS}"
  --ready-wait-seconds "${READY_WAIT_SECONDS}"
)
SESSION_ARGS+=("${EXTRA_ARGS[@]}")

echo "[SensorAgent] Starting industrial simulation agent loop..."
PYTHONPATH="${ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}" "${PYTHON_BIN}" "${SESSION_ARGS[@]}"
