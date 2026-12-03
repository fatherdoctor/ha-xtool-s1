"""Constants for the xTool S1 integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "xtool_s1"

MANUFACTURER: Final = "xTool"
MODEL: Final = "S1"

# Network ports the S1 firmware exposes:
#   * 8080  -> HTTP REST gateway (POST /cmd write path, GET /system reads)
#   * 8081  -> WebSocket state push (M2003 snapshots, M222/M810/... deltas)
#   * 20000 -> UDP JSON discovery beacon
HTTP_PORT: Final = 8080
WS_PORT: Final = 8081
UDP_DISCOVERY_PORT: Final = 20000

# DataUpdateCoordinator fallback poll interval.
# State arrives via WebSocket push; this interval only acts as a watchdog
# to detect a dead connection and trigger reconnect.
UPDATE_INTERVAL_SECONDS: Final = 30

# Reconnect back-off ladder (seconds). The xTool Creative Space app can
# kick the WebSocket — once we get kicked we don't want to immediately
# fight the app for the connection. The ladder ramps from a quick first
# retry up to 5 minutes for the persistent-app case.
RECONNECT_BACKOFF_SECONDS: Final = (1.0, 5.0, 15.0, 60.0, 300.0)

# Coexist-mode thresholds. If we observe at least KICK_LIMIT disconnects
# within KICK_WINDOW seconds, we assume the XCS desktop app is open and
# switch the coordinator into "coexist" mode where the WebSocket is
# considered best-effort and HTTP is used as the primary heartbeat.
COEXIST_KICK_LIMIT: Final = 3
COEXIST_KICK_WINDOW: Final = 30.0
COEXIST_HEARTBEAT_INTERVAL: Final = 10.0
COEXIST_RECOVERY_AFTER: Final = 60.0

# How often to refresh the M2008 lifetime counters (seconds). They only
# tick once per second on the device side and we don't want to spam.
STATS_POLL_INTERVAL: Final = 300.0

# How often to poll the logs.txt file for per-tool counters (seconds).
LOGFILE_POLL_INTERVAL: Final = 600.0

# Truncate logs.txt when it exceeds this size (bytes). The firmware
# stops writing when the file gets too large, so we clear it to keep
# the counters fresh. 1 MB is plenty for the last few boot cycles.
LOGFILE_MAX_SIZE: Final = 1_000_000

# Keep the last N raw HTTP/WS frames in memory for on-demand debug exports.
RAW_PROTOCOL_RING_BUFFER_SIZE: Final = 250

# Limit how many JSON debug exports we keep under HA's /local directory.
DEBUG_EXPORT_KEEP_FILES: Final = 5

# Time to wait for the first M2003 reply during config-flow validation.
CONFIG_FLOW_PROBE_TIMEOUT: Final = 8.0

# --- Network scan ----------------------------------------------------------

# Maximum number of hosts a single scan may probe. /22 = 1024 hosts.
# Larger ranges are rejected with a "network_too_large" error.
SCAN_MAX_HOSTS: Final = 1024

# Parallel TCP probes. 64 keeps a /24 scan under ~5s in typical home nets.
SCAN_DEFAULT_CONCURRENCY: Final = 64

# Per-host timeouts (seconds) — used by the legacy TCP scan path.
SCAN_TCP_TIMEOUT: Final = 0.8
SCAN_WS_TIMEOUT: Final = 3.0

# UDP discovery (port 20000) — the S1 replies to a JSON broadcast on the
# local LAN with its IP, name and sub-firmware version. We use this in
# the config-flow scan_network step instead of a TCP/WS sweep.
UDP_DISCOVERY_TIMEOUT: Final = 2.0
UDP_DISCOVERY_BROADCAST_ADDR: Final = "255.255.255.255"

# Translation keys for sensor entities. Each key MUST exist in:
#   - strings.json -> entity.sensor.<key>.name
#   - translations/en.json
#   - translations/de.json
#   - icons.json -> entity.sensor.<key>.default
SENSOR_STATUS: Final = "status"
SENSOR_FIRMWARE_VERSION: Final = "firmware_version"
SENSOR_FIRMWARE_AUX_1: Final = "firmware_aux_1"
SENSOR_FIRMWARE_AUX_2: Final = "firmware_aux_2"
SENSOR_FIRMWARE_TOOL: Final = "firmware_tool"
SENSOR_SERIAL_NUMBER: Final = "serial_number"
SENSOR_TOOL_TYPE: Final = "tool_type"
SENSOR_TOOL_NAME: Final = "tool_name"
SENSOR_TOOL_POWER: Final = "tool_power"
SENSOR_TOOL_FIRMWARE: Final = "tool_firmware"
SENSOR_TOOL_CAPABILITIES: Final = "tool_capabilities"
SENSOR_TOOL_RUNTIME: Final = "tool_runtime"
SENSOR_TOOL_OFFSET_X: Final = "tool_offset_x"
SENSOR_TOOL_OFFSET_Y: Final = "tool_offset_y"
SENSOR_JOB_FILE: Final = "job_file"
SENSOR_POSITION_X: Final = "position_x"
SENSOR_POSITION_Y: Final = "position_y"
SENSOR_POSITION_Z: Final = "position_z"
SENSOR_PROBE_Z: Final = "probe_z"
SENSOR_LIGHT_BRIGHTNESS: Final = "light_brightness"
SENSOR_WORKING_TIME: Final = "working_time"
SENSOR_STANDBY_TIME: Final = "standby_time"
SENSOR_SESSION_COUNT: Final = "session_count"
SENSOR_LAST_JOB_OUTCOME: Final = "last_job_outcome"
SENSOR_LID_SENSOR: Final = "lid_sensor"

BINARY_SENSOR_RUNNING: Final = "running"
BINARY_SENSOR_ALARM: Final = "alarm"
BINARY_SENSOR_CONNECTION: Final = "connection"
BINARY_SENSOR_PAUSED: Final = "paused"
BINARY_SENSOR_LAST_JOB_ABORTED: Final = "last_job_aborted"
BINARY_SENSOR_JOB_ARMED: Final = "job_armed"
BINARY_SENSOR_LID_DETECTION: Final = "lid_detection"
BINARY_SENSOR_LID: Final = "lid"

LIGHT_FILL_LIGHT: Final = "fill_light"

BUTTON_STOP: Final = "stop"
BUTTON_PAUSE: Final = "pause"
BUTTON_RESUME: Final = "resume"
BUTTON_CREATE_DEBUG_EXPORT: Final = "create_debug_export"

# Status enum values reported via the `status` sensor.
# These MUST be lowercase, snake_case, and matched 1:1 in
# strings.json -> entity.sensor.status.state.<value>.
STATUS_IDLE: Final = "idle"
STATUS_READY: Final = "ready"
STATUS_MEASURING: Final = "measuring"
STATUS_PREPARING: Final = "preparing"
STATUS_FRAME: Final = "frame"
STATUS_MOTION: Final = "motion"
STATUS_STARTING: Final = "starting"
STATUS_RUNNING: Final = "running"
STATUS_PAUSED: Final = "paused"
STATUS_FINISHING: Final = "finishing"
STATUS_UNKNOWN: Final = "unknown"

STATUS_OPTIONS: Final = (
    STATUS_IDLE,
    STATUS_READY,
    STATUS_MEASURING,
    STATUS_PREPARING,
    STATUS_FRAME,
    STATUS_MOTION,
    STATUS_STARTING,
    STATUS_RUNNING,
    STATUS_PAUSED,
    STATUS_FINISHING,
    STATUS_UNKNOWN,
)

# Mapping of S1 work-state codes (from M222) to status enum values.
# Verified live against hilman2's device 2026-04-08/09.
WORK_STATE_MAP: Final[dict[str, str]] = {
    "S1": STATUS_READY,
    "S3": STATUS_IDLE,
    "S10": STATUS_MEASURING,
    "S11": STATUS_FRAME,
    "S12": STATUS_MOTION,
    "S13": STATUS_STARTING,
    "S14": STATUS_RUNNING,
    "S15": STATUS_PAUSED,
    "S18": STATUS_PREPARING,
    "S19": STATUS_FINISHING,
}

# Work-state codes that count as "the laser is actively running a job".
RUNNING_WORK_STATES: Final = frozenset({"S13", "S14", "S15", "S19"})

# Last-job-outcome enum values exposed via sensor.last_job_outcome.
OUTCOME_IDLE: Final = "idle"
OUTCOME_RUNNING: Final = "running"
OUTCOME_PAUSED: Final = "paused"
OUTCOME_COMPLETED: Final = "completed"
OUTCOME_ABORTED: Final = "aborted"

OUTCOME_OPTIONS: Final = (
    OUTCOME_IDLE,
    OUTCOME_RUNNING,
    OUTCOME_PAUSED,
    OUTCOME_COMPLETED,
    OUTCOME_ABORTED,
)

# --- Device commands -------------------------------------------------------
# Job-control M-codes sent via POST /cmd. All verified against
# hilman2's S1 on 2026-04-09 from a real Wireshark capture.
#
#   Stop  -> M108     (verified — device acks "M108 ok")
#   Pause -> M22 S1   (verified — device echoes M22 S1 + transitions
#                      M222 to S15 + dims fill light to A1 S0)
#   Resume -> M22 S2   (verified — device resumes immediately, no
#                      physical button press required)
MCODE_STOP: Final = "M108"
MCODE_PAUSE: Final = "M22 S1"
MCODE_RESUME: Final = "M22 S2"

# Tool-power -> human-readable tool name lookup.
# ``M116.Y`` is the verified wattage field and is available even when a
# tool-firmware fingerprint is unknown. Verified names are used where we
# have captures; the remaining entries intentionally stay wattage-generic.
TOOL_POWER_NAMES: Final[dict[int, str]] = {
    2: "Infrared 2 W",
    3: "Laser 3 W",
    10: "Diode 10 W",
    20: "Diode 20 W",
    40: "Diode 40 W",
}

# Tool-firmware fingerprint -> human-readable tool name lookup.
# Populated by observation; expand as new tool variants are tested.
TOOL_FIRMWARE_NAMES: Final[dict[str, str]] = {
    "V40.32.009.2122.01 B1": "Diode 40 W",
    "V40.32.008.2122.01 B3": "Infrared 2 W",
}


def resolve_tool_name(
    *, tool_power_w: int | None, firmware_fingerprint: str | None
) -> str | None:
    """Resolve the installed tool name from the best available signal.

    The preferred signal is ``M116.Y`` because the protocol docs confirm it
    is the head wattage and the S1 firmware itself stores per-tool counters
    by wattage bucket. ``M1199`` remains a useful fallback when wattage is
    absent and still acts as a diagnostic fingerprint for known heads.
    """
    if tool_power_w is not None:
        return TOOL_POWER_NAMES.get(tool_power_w, f"Laser {tool_power_w} W")
    if firmware_fingerprint is None:
        return None
    return TOOL_FIRMWARE_NAMES.get(firmware_fingerprint, "Unknown")
