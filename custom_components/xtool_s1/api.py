"""Network client and protocol parser for the xTool S1 laser engraver.

The S1 exposes three network surfaces, all unauthenticated on the local
LAN:

* **TCP 8081 — WebSocket**: pushes state frames in real time. Uses a flat
  M-code dialect (M2003 JSON snapshot, M222/M810/M340/M303/M313/M9039
  push deltas). The xTool Creative Space app can kick this socket while
  it's active — we have to handle that gracefully.
* **TCP 8080 — HTTP REST**: a thin command gateway. ``POST /cmd`` with a
  newline-separated body queues M-codes into the same machine pipeline
  as the WebSocket. The HTTP write path **survives concurrent app
  activity** that kicks the WS — so it's the right place for any write
  operation we expose to HA. ``GET /system?action={mac,version}`` are
  the only working reads.
* **UDP 20000 — JSON discovery**: the S1 replies to a broadcast
  ``{"requestId": <int>}`` with its IP, name and sub-firmware version.
  Used by the config-flow scan to find the device on the LAN.

Critical M-code reference (verified against real hardware
2026-04-08 against hilman2's device):

* ``M2003`` → request full status JSON snapshot, reply on the WS
* ``M303``  → ping / refresh X+Y position, reply on the WS
* ``M222``  → push: current work-state code (``S1``/``S3``/``S10``/...)
* ``M810``  → push: currently loaded job filename
* ``M340``  → push: alarm code (``A0`` = no alarm, anything else = alarm)
* ``M313``  → push: last Z-probe reading
* ``M13``   → fill-light brightness, **read AND write** (``M13 A<n> B<n>``)
* ``M9039`` → AP2 air-cleaner status (deferred to v2)

Note about ``M13``: the original BassXT reverse-engineering work labeled
``A``/``B`` as exhaust fan speeds (a RepRap-style guess). Live testing
showed those are the internal **fill-light brightness** — moving the
brightness slider in XCS changes both fields in lockstep, the audible
exhaust fans are not represented at all in M2003. Real fan-state
discovery is a v2 task. ``M13`` is also a write command — sending
``POST /cmd`` body ``M13 A50 B50`` actually changes the brightness.

Some frames (notably ``M9039``) arrive as binary WebSocket frames with a
non-printable header/footer wrapping the M-code payload — we extract
the printable section.

Original WS protocol details were reverse-engineered in
https://github.com/BassXT/xtool/pull/23. The HTTP and UDP layers were
discovered from scratch in this project.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
import ipaddress
import json
import logging
import re
from typing import Any

import aiohttp
from aiohttp import (
    ClientError,
    ClientSession,
    ClientWebSocketResponse,
    ClientWSTimeout,
    WSMsgType,
)

from .const import (
    CONFIG_FLOW_PROBE_TIMEOUT,
    HTTP_PORT,
    MCODE_PAUSE,
    MCODE_RESUME,
    RAW_PROTOCOL_RING_BUFFER_SIZE,
    SCAN_MAX_HOSTS,
    UDP_DISCOVERY_BROADCAST_ADDR,
    UDP_DISCOVERY_PORT,
    UDP_DISCOVERY_TIMEOUT,
    WS_PORT,
)

_LOGGER = logging.getLogger(__name__)

_CONNECT_TIMEOUT = 8.0
_SEND_TIMEOUT = 5.0
_HEARTBEAT = 30.0

# --- regex patterns ---------------------------------------------------------

# M27 position payload looks like ``X-0.010 Y99.200 Z0.000 U0.000``.
_M27_AXES: dict[str, str] = {"X": "pos_x", "Y": "pos_y", "Z": "pos_z", "U": "pos_u"}

# M105 temperature payload has NO whitespace between axes: ``X0.00Y0.00Z0.00``.
_M105_RE = re.compile(r"([XYZ])([+-]?\d+\.\d+)")
_M105_AXES: dict[str, str] = {"X": "temp_x", "Y": "temp_y", "Z": "temp_z"}

# M313 probe value: ``Zxx.xxx``.
_M313_RE = re.compile(r"Z([+-]?\d+\.\d+)")

# M340 alarm code: ``Axx`` or ``A0``.
_M340_RE = re.compile(r"A(\S+)")

# M810 job file is quoted: ``"filename.gcode"`` (or ``"NULL"`` when idle).
_M810_RE = re.compile(r'"([^"]*)"')

# M303 position payload (push form): ``X-0.010 Y99.200``.
_M303_RE = re.compile(r"X([+-]?\d+\.\d+)\s+Y([+-]?\d+\.\d+)")

# M222 work-state in push form: ``Sxx``.
_M222_RE = re.compile(r"S(\S+)")

# M802 lid-detection setting: ``S0`` (enabled) or ``S1`` (disabled).
_M802_RE = re.compile(r"S(\d+)")

# M25 five-flag payload: ``X1,Y1,Z1,T0,B0``.
_M25_RE = re.compile(r"([A-Z])(\d+)")


# --- exceptions -------------------------------------------------------------


class XToolS1Error(Exception):
    """Base error for the xTool S1 client."""


class XToolS1ConnectionError(XToolS1Error):
    """Raised when the WebSocket cannot be opened or has been lost."""


class XToolS1ProtocolError(XToolS1Error):
    """Raised on malformed protocol frames or unexpected device replies."""


# --- state model ------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class XToolS1State:
    """Immutable snapshot of the S1's reported state.

    A fresh instance is emitted every time the WebSocket listener
    parses a frame, so consumers can safely diff against the previous
    snapshot.
    """

    # Static (cached across frames)
    serial_number: str | None = None
    firmware_version: str | None = None  # M99
    firmware_aux_1: str | None = None  # M1199 — also a tool fingerprint
    firmware_aux_2: str | None = None  # M2099
    firmware_tool: str | None = None  # first non-empty entry of M1098 array
    model_name: str | None = None  # M100, e.g. "xTool S1"
    tool_type: str | None = None  # M54 (always "T1" — meaning unclear)

    # Tool capability bitmap from M116. The `Y` field is the wattage.
    tool_capabilities_raw: str | None = None  # raw "X0Y40B1P1L2" string
    tool_power_w: int | None = None  # parsed from M116.Y

    # Tool mounting offset (mm) from M98.
    tool_offset_x: float | None = None
    tool_offset_y: float | None = None

    # Work state (M222)
    work_state_raw: str | None = None

    # Job
    job_file: str | None = None

    # Position / probe (mm)
    pos_x: float | None = None
    pos_y: float | None = None
    pos_z: float | None = None
    pos_u: float | None = None
    probe_z: float | None = None

    # Internal fill-light brightness (percent). Two channels (A and B)
    # but they always carry the same value via the app — see api module
    # docstring. The sensor layer only exposes one of them.
    light_brightness_a: int | None = None
    light_brightness_b: int | None = None

    # M15 light-active flag. The firmware pushes ``M15 A1 S1`` when the
    # fill light is physically on and ``M15 A1 S0`` when it dims for
    # standby / pause / idle. M13 keeps the *configured* brightness,
    # M15 tells us the *actual* on/off state.
    light_active: bool = True

    # Temperatures (°C) — currently only exposed via diagnostics
    temp_x: float | None = None
    temp_y: float | None = None
    temp_z: float | None = None

    # Alarm
    alarm_raw: str | None = None
    alarm_present: bool = False

    # Lid (door) safety. None = not read yet / device off.
    # M802 is the lid-detection setting: ``S0`` = enabled (factory
    # default, and what the firmware restores at every power-up), ``S1``
    # = disabled. Only reported on request.
    lid_detection_enabled: bool | None = None
    # M25 is a five-flag payload ``X1,Y1,Z1,T0,B0``; ``T`` is the lid
    # sensor value (0 = closed, 3 = open; 1 or 2 would mean the lid
    # sensors disagree). Only reported on request.
    lid_flags_raw: str | None = None
    lid_sensor_value: int | None = None
    # Lid open/closed, from the pushed ``M53 B1`` / ``M53 B0`` events or a
    # non-zero M25 ``T``.
    lid_open: bool | None = None

    # M22 secondary job-state indicator. Verified values:
    #   "S0" = idle / between jobs
    #   "S1" = job running, paused, OR last job was aborted (sticky!)
    #   "S2" = transient "resuming" marker
    m22_state: str | None = None

    # Multi-stage M323 OK acknowledgement counter. The hardware safety
    # lock requires TWO `M323 OK` pushes per job (one from XCS-side
    # Start, one from the physical button). Reset to 0 on M222 S3.
    m323_ack_count: int = 0

    # M2008 lifetime statistics (verified against XCS app + logs.txt):
    #   working_seconds = M2008.A — total working time across all tools
    #   session_count   = M2008.B — number of job starts
    #   standby_seconds = M2008.C — total standby time
    #   tool_runtime_seconds = M2008.D — accumulated working seconds of the
    #       currently installed tool TYPE (e.g. acc_40w_laserworktime in
    #       logs.txt). Per-wattage counter, persistent across reboots.
    working_seconds: int | None = None
    session_count: int | None = None
    standby_seconds: int | None = None
    tool_runtime_seconds: int | None = None

    # Per-tool working times parsed from logs.txt (e.g. {"40w": 3086, "2w": 880}).
    # Updated by the coordinator's logfile poll, not from WS/M-code frames.
    logfile_tool_times: dict[str, int] = field(default_factory=dict)

    # Connection liveness — derived, not from the wire
    connected: bool = False

    # Raw last-update timestamp for diagnostics
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class RawProtocolFrame:
    """Single raw HTTP/WS frame captured for diagnostics export."""

    captured_at: str
    direction: str
    payload_type: str
    payload_text: str | None = None
    payload_hex: str | None = None
    payload_length: int | None = None


def _utcnow_iso() -> str:
    """Return a compact UTC timestamp for diagnostics payloads."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


# --- parser helpers ---------------------------------------------------------


def _parse_m27_payload(value: str) -> dict[str, float]:
    """Parse an ``M27`` payload like ``X-0.010 Y99.200 Z0.000 U0.000``."""
    out: dict[str, float] = {}
    # ``str.split()`` with no arguments collapses runs of whitespace, so
    # we never see empty parts here.
    for part in value.split():
        axis = part[0]
        if axis not in _M27_AXES:
            continue
        try:
            out[_M27_AXES[axis]] = float(part[1:])
        except ValueError:
            continue
    return out


def _parse_m105_payload(value: str) -> dict[str, float]:
    """Parse a packed ``M105`` payload like ``X0.00Y0.00Z0.00``."""
    out: dict[str, float] = {}
    for match in _M105_RE.finditer(value):
        axis = match.group(1)
        # The regex constrains the axis class to ``[XYZ]`` so the lookup
        # always hits — but keep the membership test for safety.
        if axis not in _M105_AXES:  # pragma: no cover
            continue
        # The numeric group is `[+-]?\d+\.\d+`, so float() can never raise
        # here. We swallow ValueError defensively in case the regex is
        # tightened later.
        try:
            out[_M105_AXES[axis]] = float(match.group(2))
        except ValueError:  # pragma: no cover
            continue
    return out


def _parse_m13_payload(value: str) -> dict[str, int]:
    """Parse an ``M13`` light-brightness payload like ``A70 B70``.

    Despite the RepRap convention of M13 being a fan command, on the
    xTool S1 this field carries the **internal fill-light brightness**
    (0-100). Both ``A`` and ``B`` always carry the same value when set
    via xTool Creative Space — likely two physical LED banks wired to
    one logical setting. We capture both for diagnostics but only one
    sensor is exposed.
    """
    out: dict[str, int] = {}
    # ``str.split()`` with no arguments collapses whitespace, so empty
    # parts never appear here.
    for part in value.split():
        try:
            if part.startswith("A"):
                out["light_brightness_a"] = int(part[1:])
            elif part.startswith("B"):
                out["light_brightness_b"] = int(part[1:])
        except ValueError:
            continue
    return out


def _normalise_alarm(raw: str) -> tuple[str, bool]:
    """Return ``(raw_code, present)`` for an M340 payload."""
    raw = raw.strip()
    present = raw not in ("A0", "0", "")
    return raw, present


# Regex for M116 capability bitmap: matches `Y<int>` to extract wattage.
_M116_FIELD_RE = re.compile(r"([A-Z])([+-]?\d+(?:\.\d+)?)")


def _parse_m116_payload(value: str) -> dict[str, Any]:
    """Parse an ``M116`` capability bitmap like ``X0Y40B1P1L2``.

    Verified against hilman2's device 2026-04-09:
        40 W diode → X0Y40B1P1L2  (Y40 = 40 W)
        2 W IR     → X1Y2B0P0L0   (Y2  = 2 W)

    The ``Y`` field is the wattage in watts; the other letters are
    capability flags whose meanings we don't yet have enough data
    points to map. We surface the raw string for diagnostics and the
    parsed wattage as a number.
    """
    out: dict[str, Any] = {"tool_capabilities_raw": value.strip() or None}
    for match in _M116_FIELD_RE.finditer(value):
        if match.group(1) == "Y":
            # The numeric group is `[+-]?\d+(?:\.\d+)?`, so float() can never
            # raise. The suppress() is defensive in case the regex is tightened.
            with contextlib.suppress(ValueError):
                out["tool_power_w"] = int(float(match.group(2)))
            break
    return out


# Regex for M98 tool-offset payload: ``X0.32 Y25.88`` (space-separated).
_M98_RE = re.compile(r"([XY])([+-]?\d+(?:\.\d+)?)")


def _parse_m98_payload(value: str) -> dict[str, float]:
    """Parse an ``M98`` tool-mounting offset like ``X0.32 Y25.88``."""
    out: dict[str, float] = {}
    # The regex constrains group(1) to ``[XY]`` and group(2) to a numeric
    # literal, so neither the elif fall-through nor the float() ValueError
    # are reachable in practice — the defensive scaffolding is here in case
    # the regex is tightened later.
    for match in _M98_RE.finditer(value):
        try:
            if match.group(1) == "X":
                out["tool_offset_x"] = float(match.group(2))
            else:  # match.group(1) == "Y" — the regex guarantees it
                out["tool_offset_y"] = float(match.group(2))
        except ValueError:  # pragma: no cover
            continue
    return out


# Regex for M2008 lifetime counters: ``A151484 B219 C1263671 D3004``.
_M2008_RE = re.compile(r"([A-D])(\d+)")


def _parse_m2008_payload(value: str) -> dict[str, int]:
    """Parse an ``M2008`` lifetime-counter payload.

    Field mapping verified against the XCS app's statistics screen
    on 2026-04-09:
        A = working_seconds  (Arbeitszeit)
        B = session_count    (Betriebszeiten)
        C = standby_seconds  (Standby-Zeit)
        D = tool_runtime_seconds (per current tool)
    """
    out: dict[str, int] = {}
    field_map = {
        "A": "working_seconds",
        "B": "session_count",
        "C": "standby_seconds",
        "D": "tool_runtime_seconds",
    }
    # group(2) is `\d+` so int() never raises in practice — defensive only.
    for match in _M2008_RE.finditer(value):
        try:
            out[field_map[match.group(1)]] = int(match.group(2))
        except ValueError:  # pragma: no cover
            continue
    return out


def _parse_m25_payload(value: str) -> dict[str, Any]:
    """Parse an ``M25`` flag payload such as ``X1,Y1,Z1,T0,B0``.

    Only ``T`` has a known meaning: the lid sensor value, which reads
    ``T0`` with the lid closed and ``T3`` with it open (observed
    2026-12-02, firmware V40.32.015). A non-zero value counts as open.
    """
    flags = {m.group(1): int(m.group(2)) for m in _M25_RE.finditer(value)}
    if not flags:
        return {}
    out: dict[str, Any] = {"lid_flags_raw": value.strip()}
    if "T" in flags:
        out["lid_sensor_value"] = flags["T"]
        out["lid_open"] = flags["T"] != 0
    return out


# --- client -----------------------------------------------------------------

StateCallback = Callable[[XToolS1State], None]


class XToolS1Client:
    """Async WebSocket client for the xTool S1.

    The client only opens / closes the connection and parses frames.
    It does NOT manage reconnect attempts on its own — the
    :class:`XToolS1Coordinator` calls :meth:`connect` again whenever
    its watchdog poll detects the socket is down.

    Pushed state updates are delivered to subscribers registered via
    :meth:`on_state`.
    """

    def __init__(
        self,
        host: str,
        session: ClientSession,
        *,
        port: int = WS_PORT,
        http_port: int = HTTP_PORT,
    ) -> None:
        self._host = host
        self._port = port
        self._http_port = http_port
        self._session = session
        self._ws: ClientWebSocketResponse | None = None
        self._listen_task: asyncio.Task[None] | None = None
        self._state = XToolS1State()
        self._subscribers: list[StateCallback] = []
        self._lock = asyncio.Lock()
        self._raw_protocol_frames: deque[RawProtocolFrame] = deque(
            maxlen=RAW_PROTOCOL_RING_BUFFER_SIZE
        )
        self._background_tasks: set[asyncio.Task[None]] = set()

    # -- properties -----------------------------------------------------

    @property
    def host(self) -> str:
        """Return the configured device IP / hostname."""
        return self._host

    @property
    def port(self) -> int:
        """Return the configured WebSocket port."""
        return self._port

    @property
    def connected(self) -> bool:
        """Return whether the WebSocket is currently open."""
        return self._ws is not None and not self._ws.closed

    @property
    def state(self) -> XToolS1State:
        """Return the latest immutable state snapshot."""
        return self._state

    @property
    def raw_protocol_frames(self) -> list[dict[str, Any]]:
        """Return a JSON-ready copy of the raw protocol ring buffer."""
        return [
            {
                "captured_at": frame.captured_at,
                "direction": frame.direction,
                "payload_type": frame.payload_type,
                "payload_text": frame.payload_text,
                "payload_hex": frame.payload_hex,
                "payload_length": frame.payload_length,
            }
            for frame in self._raw_protocol_frames
        ]

    # -- subscriptions --------------------------------------------------

    def on_state(self, callback: StateCallback) -> Callable[[], None]:
        """Register a push callback. Returns an unsubscribe function."""
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)

        return _unsubscribe

    def _record_raw_protocol(self, direction: str, payload: str | bytes) -> None:
        """Append raw HTTP/WS traffic to the in-memory diagnostics ring buffer."""
        if isinstance(payload, bytes):
            self._raw_protocol_frames.append(
                RawProtocolFrame(
                    captured_at=_utcnow_iso(),
                    direction=direction,
                    payload_type="bytes",
                    payload_hex=payload.hex(),
                    payload_length=len(payload),
                )
            )
            return
        self._raw_protocol_frames.append(
            RawProtocolFrame(
                captured_at=_utcnow_iso(),
                direction=direction,
                payload_type="text",
                payload_text=payload,
            )
        )

    # -- lifecycle ------------------------------------------------------

    async def connect(self) -> None:
        """Open the WebSocket and start the background listener.

        Raises:
            XToolS1ConnectionError: if the socket cannot be opened.
        """
        async with self._lock:
            if self.connected:
                return
            url = f"ws://{self._host}:{self._port}/"
            try:
                self._ws = await self._session.ws_connect(
                    url,
                    timeout=ClientWSTimeout(ws_close=_CONNECT_TIMEOUT),
                    heartbeat=_HEARTBEAT,
                )
            except (TimeoutError, ClientError, OSError) as err:
                _LOGGER.debug("S1 %s ws_connect failed: %s", self._host, err)
                self._ws = None
                self._update_state(connected=False)
                raise XToolS1ConnectionError(str(err)) from err
            self._update_state(connected=True)
            self._listen_task = asyncio.create_task(
                self._listen_loop(),
                name=f"xtool_s1_listen_{self._host}",
            )
            _LOGGER.debug("S1 %s WebSocket connected", self._host)

    async def disconnect(self) -> None:
        """Cancel the listener and close the WebSocket cleanly."""
        async with self._lock:
            if self._listen_task and not self._listen_task.done():
                self._listen_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._listen_task
            self._listen_task = None
            if self._ws is not None and not self._ws.closed:
                await self._ws.close()
            self._ws = None
            self._update_state(connected=False)

    # -- commands -------------------------------------------------------

    async def request_status(self) -> None:
        """Send ``M2003`` to request a full status snapshot."""
        await self._send("M2003\n")

    async def ping(self) -> None:
        """Send ``M303`` as a keepalive / position refresh."""
        await self._send("M303\n")

    async def set_light_brightness(self, brightness: int) -> None:
        """Set the internal fill-light brightness (0-100).

        Routed through the HTTP ``POST /cmd`` gateway rather than the
        WebSocket so the write survives concurrent XCS-app activity that
        kicks WS connections. Both A and B channels carry the same
        value because the app always sets them in lockstep.

        Confirmed working against a real S1 on 2026-04-08.
        """
        clamped = max(0, min(100, int(brightness)))
        await self.send_command_http(f"M13 A{clamped} B{clamped}")
        # Update state optimistically so the entity reflects the change
        # without waiting for the next push frame.
        self._update_state(
            light_brightness_a=clamped,
            light_brightness_b=clamped,
        )

    async def stop_job(self) -> None:
        """Stop the running job (M108).

        Verified live against hilman2's S1 on 2026-04-09: the XCS
        desktop app sends ``M108`` (no args) and the device executes
        the stop sequence (M108 ok ack → M222 S18 → S1 → S3, with M22
        sticky at S1 as the abnormal-finish marker).

        Routed through HTTP ``POST /cmd`` so the command survives any
        concurrent XCS-app activity.
        """
        await self.send_command_http("M108")

    async def pause_job(self) -> None:
        """Pause the running job.

        Verified live against hilman2's S1 on 2026-04-09: the XCS
        desktop app sends a bare ``M22 S1`` and the device responds
        with a ``M22 S1`` echo, ``M222 S15`` (paused state) and
        ``M15 A1 S0`` (fill light off). Routed via HTTP ``POST /cmd``
        so the command survives concurrent XCS-app activity.
        """
        await self.send_command_http(MCODE_PAUSE)

    async def resume_job(self) -> None:
        """Resume a paused job.

        Verified live against hilman2's S1 on 2026-04-09: sending
        ``M22 S2`` via HTTP ``POST /cmd`` resumes the job immediately
        without requiring a physical button press. The device
        transitions ``M222`` from S15 back to S14 (Running).
        """
        await self.send_command_http(MCODE_RESUME)

    async def upload_job(self, gcode: str, task_id: str) -> None:
        """Upload a gcode file to the laser's SD card.

        Uses ``POST /upload?taskId=<uuid>&filename=tmp.gcode`` — the
        same endpoint the XCS app uses. The file is staged as
        ``tmp.gcode`` on the SD card but does NOT start automatically.
        """
        body = gcode if gcode.endswith("\n") else gcode + "\n"
        try:
            async with self._session.post(
                f"{self._http_base}/upload",
                params={"taskId": task_id, "filename": "tmp.gcode"},
                data=body.encode("utf-8"),
                timeout=aiohttp.ClientTimeout(total=30.0),
                headers={"Content-Type": "text/plain"},
            ) as resp:
                if resp.status != 200:
                    raise XToolS1ConnectionError(
                        f"HTTP /upload returned status {resp.status}"
                    )
                await resp.read()
        except (TimeoutError, ClientError, OSError) as err:
            raise XToolS1ConnectionError(str(err)) from err

    async def download_job(self) -> str:
        """Download the current ``tmp.gcode`` from the laser's SD card."""
        try:
            async with self._session.get(
                f"{self._http_base}/gcode/tmp.gcode",
                timeout=aiohttp.ClientTimeout(total=30.0),
            ) as resp:
                if resp.status != 200:
                    raise XToolS1ConnectionError(
                        f"HTTP /gcode/tmp.gcode returned status {resp.status}"
                    )
                return await resp.text()
        except (TimeoutError, ClientError, OSError) as err:
            raise XToolS1ConnectionError(str(err)) from err

    async def start_job_sequence(self) -> None:
        """Run the WebSocket start sequence (M322, M330, M323 x2).

        After this method returns, the laser is armed and waiting for
        the user to press the physical Start button. The method must
        be called while the WebSocket is connected — it raises
        ``XToolS1ConnectionError`` otherwise.

        Verified against hilman2's S1 on 2026-04-09. These commands
        MUST go through the WebSocket — HTTP ``POST /cmd`` is silently
        ignored for the start sequence.
        """
        await self._send("M322 S1\n")
        await asyncio.sleep(0.3)
        await self._send("M330 S0\n")
        await asyncio.sleep(0.3)
        await self._send("M323 S1\n")
        await asyncio.sleep(0.5)
        await self._send("M323 S1\n")

    async def request_stats(self) -> None:
        """Request a fresh M2008 lifetime-counter push.

        The S1 doesn't push M2008 spontaneously — we have to ask. The
        coordinator calls this on a slow timer (every few minutes) so
        the working/standby/session counters stay reasonably current
        without spamming the device.
        """
        await self.send_command_http("M2008")

    async def request_lid_state(self, *, detection: bool) -> None:
        """Ask for the lid sensor flags (``M25``) and optionally the
        lid-detection setting (``M802``).

        Both are bare reads (an M-code with no arguments is a read, see
        ``docs/PROTOCOL.md`` §5.5h); the device answers on the
        WebSocket. Neither is pushed spontaneously, so the coordinator
        polls them.
        """
        await self._send("M25\n")
        if detection:
            await self._send("M802\n")

    def _schedule_lid_refresh(self) -> None:
        """Read ``M25`` again right after a lid event (fire and forget)."""
        if not self.connected:
            return
        task = asyncio.get_running_loop().create_task(self._send_quietly("M25\n"))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _send_quietly(self, text: str) -> None:
        """Send a read; a dropped connection is handled by the coordinator."""
        try:
            await self._send(text)
        except XToolS1ConnectionError:
            return

    # -- HTTP gateway (port 8080) --------------------------------------

    @property
    def http_port(self) -> int:
        """Return the configured HTTP port."""
        return self._http_port

    @property
    def _http_base(self) -> str:
        return f"http://{self._host}:{self._http_port}"

    async def send_command_http(self, gcode: str | list[str]) -> None:
        """Send one or more M-codes via the HTTP ``POST /cmd`` gateway.

        Fire-and-forget — the device acks with ``{"result":"ok"}`` and
        the actual M-code reply (if any) is delivered as a WebSocket
        push frame to all connected clients. We do NOT depend on the
        WS being open here: HTTP writes work even when the XCS app has
        kicked us off the WS.

        Raises:
            XToolS1ConnectionError: if the HTTP request fails.
        """
        if isinstance(gcode, str):
            body_str = gcode if gcode.endswith("\n") else gcode + "\n"
        else:
            body_str = "".join(
                (line if line.endswith("\n") else line + "\n") for line in gcode
            )
        self._record_raw_protocol("http send /cmd", body_str)
        try:
            async with self._session.post(
                f"{self._http_base}/cmd",
                data=body_str.encode("ascii"),
                timeout=aiohttp.ClientTimeout(total=_SEND_TIMEOUT),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ) as resp:
                if resp.status != 200:
                    raise XToolS1ConnectionError(
                        f"HTTP /cmd returned status {resp.status}"
                    )
                # Drain the body so the connection can be released.
                await resp.read()
        except (TimeoutError, ClientError, OSError) as err:
            _LOGGER.debug("S1 %s HTTP /cmd failed: %s", self._host, err)
            raise XToolS1ConnectionError(str(err)) from err

    async def fetch_mac_http(self) -> str | None:
        """Read the device MAC via ``GET /system?action=mac``."""
        return await self._fetch_system_action("mac")

    async def fetch_subfirmware_http(self) -> str | None:
        """Read the sub-firmware version via ``GET /system?action=version``.

        This is the same string the WS-side ``M2099`` field carries.
        Useful as a lightweight HTTP heartbeat when the WS is being
        kicked by the app.
        """
        return await self._fetch_system_action("version")

    async def fetch_logfile_tail(self, tail_bytes: int = 5000) -> str | None:
        """Download the last ``tail_bytes`` of ``/gcode/logs.txt``.

        Uses an HTTP Range header so we don't pull the entire multi-MB
        file. Returns None if the file is unavailable (job running,
        device off).
        """
        try:
            async with self._session.get(
                f"{self._http_base}/gcode/logs.txt",
                headers={"Range": f"bytes=-{tail_bytes}"},
                timeout=aiohttp.ClientTimeout(total=10.0),
            ) as resp:
                if resp.status not in (200, 206):
                    return None
                return await resp.text(encoding="utf-8", errors="replace")
        except (TimeoutError, ClientError, OSError):
            return None

    async def fetch_logfile_size(self) -> int | None:
        """Return the size of ``/gcode/logs.txt`` in bytes, or None."""
        try:
            async with self._session.head(
                f"{self._http_base}/gcode/logs.txt",
                timeout=aiohttp.ClientTimeout(total=_SEND_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    return None
                length = resp.headers.get("Content-Length")
                return int(length) if length else None
        except (TimeoutError, ClientError, OSError, ValueError):
            return None

    async def truncate_logfile(self) -> None:
        """Overwrite ``logs.txt`` with an empty body to free SD space."""
        try:
            async with self._session.post(
                f"{self._http_base}/upload",
                params={"filename": "logs.txt"},
                data=b"",
                timeout=aiohttp.ClientTimeout(total=_SEND_TIMEOUT),
                headers={"Content-Type": "text/plain"},
            ) as resp:
                await resp.read()
        except (TimeoutError, ClientError, OSError):
            pass  # best-effort cleanup

    async def _fetch_system_action(self, action: str) -> str | None:
        try:
            async with self._session.get(
                f"{self._http_base}/system",
                params={"action": action},
                timeout=aiohttp.ClientTimeout(total=_SEND_TIMEOUT),
            ) as resp:
                if resp.status != 200:
                    return None
                text = await resp.text()
                self._record_raw_protocol(f"http recv /system?action={action}", text)
                text = text.strip()
                return text or None
        except (TimeoutError, ClientError, OSError) as err:
            _LOGGER.debug("S1 %s /system?action=%s failed: %s", self._host, action, err)
            raise XToolS1ConnectionError(str(err)) from err

    async def probe_initial_state(
        self, timeout: float = CONFIG_FLOW_PROBE_TIMEOUT
    ) -> XToolS1State:
        """Connect, request status, and wait for a populated state.

        Used by the config flow as the test-before-configure check.
        Raises XToolS1ConnectionError on connect failure or timeout.
        """
        await self.connect()
        try:
            await self.request_status()
        except XToolS1ConnectionError:
            await self.disconnect()
            raise
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if self._state.serial_number is not None:
                return self._state
            await asyncio.sleep(0.1)
        raise XToolS1ConnectionError(
            f"S1 {self._host} did not return a serial number within {timeout:.1f}s"
        )

    async def _send(self, text: str) -> None:
        if not self.connected:
            raise XToolS1ConnectionError(f"S1 {self._host} not connected")
        assert self._ws is not None  # nosec - guarded by `connected` above
        self._record_raw_protocol("ws send", text)
        try:
            await asyncio.wait_for(self._ws.send_str(text), timeout=_SEND_TIMEOUT)
        except (TimeoutError, ClientError, OSError) as err:
            _LOGGER.debug("S1 %s send error: %s", self._host, err)
            raise XToolS1ConnectionError(str(err)) from err

    # -- listener -------------------------------------------------------

    async def _listen_loop(self) -> None:
        """Read frames from the WebSocket until it closes."""
        ws = self._ws
        if ws is None:  # pragma: no cover — only happens on a torn-down race
            return
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    self._handle_frame(msg.data)
                elif msg.type == WSMsgType.BINARY:
                    self._handle_binary_frame(msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR, WSMsgType.CLOSED):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("S1 %s listen loop error: %s", self._host, err)
        finally:
            _LOGGER.debug("S1 %s listener stopped", self._host)
            self._ws = None
            self._update_state(connected=False)

    def _handle_binary_frame(self, payload: bytes) -> None:
        """Extract a textual M-code payload from a binary frame, if any.

        Some S1 frames (notably M9039) arrive as binary blobs with
        non-printable header/footer bytes wrapping a printable M-code
        body. We pull out the printable section and feed it back into
        the regular text-frame handler.
        """
        self._record_raw_protocol("ws recv binary", payload)
        # latin-1 always succeeds (every byte maps to a codepoint), so
        # there's no UnicodeDecodeError path to guard.
        decoded = payload.decode("latin-1")
        # Stop the match at the first control byte so trailing junk
        # doesn't end up inside the captured M-code payload.
        match = re.search(r"(M\d+ [^\x00-\x1f]+)", decoded)
        if match:
            self._handle_frame(match.group(1))

    def _handle_frame(self, text: str) -> None:
        """Parse a single text frame and emit a state update if anything changed."""
        self._record_raw_protocol("ws recv text", text)
        text = text.strip()
        if not text:
            return
        try:
            updates = self._parse_frame(text)
        except (json.JSONDecodeError, ValueError) as err:
            _LOGGER.debug(
                "S1 %s frame parse error: %s | text=%r", self._host, err, text
            )
            return
        if updates:
            self._update_state(**updates)

    def _parse_frame(self, text: str) -> dict[str, Any]:  # noqa: PLR0911, PLR0912
        """Map a single frame to a dict of state updates.

        The dispatch is intentionally flat: each M-code branch is short
        and self-contained, so PLR0911/PLR0912 are silenced for the sake
        of readability.
        """
        # M2003 full snapshot — JSON body glued to the prefix.
        if text.startswith("M2003{"):
            return self._parse_m2003_snapshot(text[len("M2003") :])

        # Push frames are ``M<code> <payload>``.
        if " " not in text:
            return {}
        head, _, tail = text.partition(" ")

        if head == "M222":
            match = _M222_RE.search(tail)
            if not match:
                return {}
            return {"work_state_raw": "S" + match.group(1)}

        if head == "M810":
            match = _M810_RE.search(tail)
            if not match:
                return {}
            value = match.group(1)
            return {"job_file": None if value.upper() == "NULL" else value}

        if head == "M340":
            match = _M340_RE.search(tail)
            if not match:
                return {}
            raw, present = _normalise_alarm(match.group(0))
            return {"alarm_raw": raw, "alarm_present": present}

        if head == "M303":
            match = _M303_RE.search(tail)
            if not match:
                return {}
            # The regex captures numeric `[+-]?\d+\.\d+` groups; the
            # float() conversions cannot raise. The except is defensive.
            try:
                return {"pos_x": float(match.group(1)), "pos_y": float(match.group(2))}
            except ValueError:  # pragma: no cover
                return {}

        if head == "M313":
            match = _M313_RE.search(tail)
            if not match:
                return {}
            try:
                return {"probe_z": float(match.group(1))}
            except ValueError:  # pragma: no cover
                return {}

        if head == "M2008":
            return _parse_m2008_payload(tail)

        if head == "M22":
            # `M22 S1`, `M22 S2`, `M22 S0` — secondary job-state indicator.
            stripped = tail.strip()
            return {"m22_state": stripped} if stripped else {}

        if head == "M323":
            # Each `M323 OK` push counts as one acknowledgement step in
            # the multi-stage hardware safety lock.
            stripped = tail.strip().upper()
            if stripped == "OK":
                return {"m323_ack_count": self._state.m323_ack_count + 1}
            return {}

        if head == "M116":
            return _parse_m116_payload(tail)

        if head == "M98":
            return _parse_m98_payload(tail)

        if head == "M802":
            # ``M802 S0`` = lid detection enabled, ``M802 S1`` = disabled
            # (xTool support article 1147; verified read and write on a
            # real S1 2026-11-29).
            match = _M802_RE.search(tail)
            if not match:
                return {}
            return {"lid_detection_enabled": match.group(1) == "0"}

        if head == "M25":
            return _parse_m25_payload(tail)

        if head == "M53":
            # Hardware event bus. ``B1`` = lid opened, ``B0`` = lid closed;
            # other events are not mapped here. A lid event also triggers
            # a fresh ``M25`` read so the raw sensor value follows the lid.
            event = tail.strip().upper()
            if event in ("B0", "B1"):
                self._schedule_lid_refresh()
                return {"lid_open": event == "B1"}
            return {}

        if head == "M15":
            # ``M15 A1 S0`` = light physically off (standby/pause)
            # ``M15 A1 S1`` = light physically on
            # Verified in XCS logs and Wireshark capture 2026-04-09.
            if "S1" in tail:
                return {"light_active": True}
            if "S0" in tail:
                return {"light_active": False}
            return {}

        # v2: AP2 support — M9039 air-cleaner frames go here.

        return {}

    def _parse_m2003_snapshot(self, json_str: str) -> dict[str, Any]:  # noqa: PLR0912
        """Parse the JSON body of an ``M2003`` reply.

        Each M-code is a separate field that may or may not be present
        in the snapshot — the dispatch is intentionally flat for
        readability, so PLR0912 is silenced.
        """
        data = json.loads(json_str)
        if not isinstance(data, dict):
            raise XToolS1ProtocolError("M2003 body is not a JSON object")
        out: dict[str, Any] = {}

        if (m222 := data.get("M222")) is not None:
            raw = str(m222).strip()
            if raw and not raw.startswith("S"):
                raw = "S" + raw
            out["work_state_raw"] = raw or None

        if (m27 := data.get("M27")) is not None:
            out.update(_parse_m27_payload(str(m27)))

        if (m310 := data.get("M310")) is not None:
            out["serial_number"] = str(m310).strip() or None

        if (m99 := data.get("M99")) is not None:
            out["firmware_version"] = str(m99).strip() or None

        # Sub-firmwares (M1199 / M2099) and tool firmware (M1098 array).
        # The M1098 field is a 10-slot array; we surface the first
        # non-empty entry as the active tool firmware.
        if (m1199 := data.get("M1199")) is not None:
            out["firmware_aux_1"] = str(m1199).strip() or None
        if (m2099 := data.get("M2099")) is not None:
            out["firmware_aux_2"] = str(m2099).strip() or None
        if isinstance((m1098 := data.get("M1098")), list):
            for slot in m1098:
                if isinstance(slot, str) and slot.strip():
                    out["firmware_tool"] = slot.strip()
                    break

        if (m100 := data.get("M100")) is not None:
            out["model_name"] = str(m100).strip() or None

        if (m54 := data.get("M54")) is not None:
            out["tool_type"] = str(m54).strip() or None

        if (m105 := data.get("M105")) is not None:
            out.update(_parse_m105_payload(str(m105)))

        if (m13 := data.get("M13")) is not None:
            out.update(_parse_m13_payload(str(m13)))

        if (m340 := data.get("M340")) is not None:
            raw, present = _normalise_alarm(str(m340))
            out["alarm_raw"] = raw
            out["alarm_present"] = present

        if (m810 := data.get("M810")) is not None:
            value = str(m810).strip().strip('"')
            out["job_file"] = None if value.upper() == "NULL" else value

        # M116 — tool capability bitmap (Y field = wattage)
        if (m116 := data.get("M116")) is not None:
            out.update(_parse_m116_payload(str(m116)))

        # M98 — tool mounting offset (X, Y) in mm
        if (m98 := data.get("M98")) is not None:
            out.update(_parse_m98_payload(str(m98)))

        return out

    # -- state plumbing -------------------------------------------------

    def _update_state(self, **changes: Any) -> None:
        """Apply ``changes`` and notify subscribers."""
        if not changes:
            return
        self._state = replace(self._state, **changes)
        for callback in list(self._subscribers):
            try:
                callback(self._state)
            except Exception:
                _LOGGER.exception("S1 %s subscriber callback failed", self._host)

    # -- async context manager -----------------------------------------

    async def __aenter__(self) -> XToolS1Client:
        await self.connect()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.disconnect()


# --- network discovery ------------------------------------------------------


@dataclass(slots=True, frozen=True)
class DiscoveredDevice:
    """A device found by :func:`discover_devices`.

    The fields populated by the UDP discovery beacon (host, name,
    firmware_version) are always present; serial_number is filled in
    later by a WebSocket M2003 probe in the config flow.
    """

    host: str
    name: str | None = None
    firmware_version: str | None = None
    serial_number: str | None = None


class NetworkTooLargeError(XToolS1Error):
    """Raised when a CIDR range passed to :func:`parse_network` is too large."""


def parse_network(value: str) -> ipaddress.IPv4Network:
    """Parse a CIDR string and reject ranges that are too large.

    Used by the config flow to validate the user's broadcast input.

    Raises:
        ValueError: if ``value`` is not a valid CIDR.
        NetworkTooLargeError: if the network has more than
            :data:`SCAN_MAX_HOSTS` hosts.
    """
    network = ipaddress.IPv4Network(value, strict=False)
    if network.num_addresses > SCAN_MAX_HOSTS:
        raise NetworkTooLargeError(
            f"network {network} has {network.num_addresses} hosts; "
            f"max is {SCAN_MAX_HOSTS}"
        )
    return network


# --- UDP discovery ---------------------------------------------------------


def _resolve_broadcast_target(target: str) -> str:
    """Turn a CIDR (or plain IP) into a broadcast address.

    ``192.168.1.0/24``  → ``192.168.1.255``
    ``192.168.1.255``   → ``192.168.1.255``
    ``255.255.255.255`` → ``255.255.255.255``
    """
    try:
        return str(ipaddress.IPv4Network(target, strict=False).broadcast_address)
    except ValueError:
        # Already a plain IP — pass through.
        return target


class _UDPDiscoveryProtocol(asyncio.DatagramProtocol):
    """Collect JSON discovery replies from xTool S1 devices on UDP 20000."""

    def __init__(self, request_id: int) -> None:
        self.request_id = request_id
        self.replies: list[DiscoveredDevice] = []
        self._seen_hosts: set[str] = set()

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        host = addr[0]
        if host in self._seen_hosts:
            return
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        # The S1 echoes the requestId — drop foreign replies just in case.
        if payload.get("requestId") not in (self.request_id, str(self.request_id)):
            return
        self._seen_hosts.add(host)
        name = payload.get("name") or None
        version = payload.get("version") or None
        ip = str(payload.get("ip") or host)
        self.replies.append(
            DiscoveredDevice(
                host=ip,
                name=name,
                firmware_version=version,
            )
        )


async def discover_via_udp(
    broadcast_target: str = UDP_DISCOVERY_BROADCAST_ADDR,
    *,
    port: int = UDP_DISCOVERY_PORT,
    timeout: float = UDP_DISCOVERY_TIMEOUT,
    request_id: int | None = None,
) -> list[DiscoveredDevice]:
    """Broadcast a JSON discovery request and collect S1 replies.

    Sends ``{"requestId": <id>}`` to ``broadcast_target`` on UDP
    ``port`` and listens for ``timeout`` seconds. Every xTool S1 on the
    LAN that receives the broadcast answers with its IP, name and
    sub-firmware version.

    ``broadcast_target`` may be either a plain IP literal (in which
    case the request is sent unicast — useful when you already know
    the host) or a CIDR (in which case its broadcast address is used).
    The ``port`` parameter is overridable to make the function unit
    testable against a fake UDP server on a high port.
    """
    if request_id is None:
        request_id = int.from_bytes(__import__("os").urandom(3), "big")
    target = _resolve_broadcast_target(broadcast_target)
    payload = json.dumps({"requestId": request_id}).encode("ascii")

    loop = asyncio.get_running_loop()
    protocol = _UDPDiscoveryProtocol(request_id)
    transport, _ = await loop.create_datagram_endpoint(
        lambda: protocol,
        local_addr=("0.0.0.0", 0),
        allow_broadcast=True,
    )
    try:
        transport.sendto(payload, (target, port))
        await asyncio.sleep(timeout)
    finally:
        transport.close()
    return list(protocol.replies)


async def discover_devices(
    session: ClientSession,
    broadcast_target: str = UDP_DISCOVERY_BROADCAST_ADDR,
    *,
    port: int = UDP_DISCOVERY_PORT,
    timeout: float = UDP_DISCOVERY_TIMEOUT,
) -> list[DiscoveredDevice]:
    """Find xTool S1 devices on the local network.

    Thin wrapper around :func:`discover_via_udp` — kept as the public
    entry point so callers don't need to know whether the underlying
    transport is UDP, TCP, or anything else. The ``session`` argument
    is unused for the UDP path but kept for backwards compatibility
    with callers that want a future fallback to switch to.
    """
    del session  # reserved for a future HTTP-based fallback
    return await discover_via_udp(broadcast_target, port=port, timeout=timeout)
