"""Tests for the lid entities: M802 lid detection, M25 lid sensor, M53 lid events."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.xtool_s1.api import (
    XToolS1Client,
    XToolS1ConnectionError,
    XToolS1State,
    _parse_m25_payload,
)
from custom_components.xtool_s1.binary_sensor import BINARY_SENSOR_DESCRIPTIONS
from custom_components.xtool_s1.const import (
    BINARY_SENSOR_LID,
    BINARY_SENSOR_LID_DETECTION,
    DOMAIN,
    SENSOR_LID_SENSOR,
)
from custom_components.xtool_s1.coordinator import XToolS1Coordinator
from custom_components.xtool_s1.sensor import SENSOR_DESCRIPTIONS

from .const import MOCK_HOST, MOCK_SERIAL

# --- pure parser ------------------------------------------------------------


def test_parse_m25_closed() -> None:
    """``T0`` is a closed lid."""
    assert _parse_m25_payload("X1,Y1,Z1,T0,B0") == {
        "lid_flags_raw": "X1,Y1,Z1,T0,B0",
        "lid_sensor_value": 0,
        "lid_open": False,
    }


def test_parse_m25_open() -> None:
    """``T3`` (both lid sensors open) is an open lid."""
    out = _parse_m25_payload(" X1,Y0,Z0,T3,B0 ")
    assert out["lid_sensor_value"] == 3
    assert out["lid_open"] is True
    assert out["lid_flags_raw"] == "X1,Y0,Z0,T3,B0"


def test_parse_m25_without_t_keeps_raw_only() -> None:
    """Flags without ``T`` only update the raw string."""
    assert _parse_m25_payload("X1,Y1") == {"lid_flags_raw": "X1,Y1"}


def test_parse_m25_garbage() -> None:
    """Nothing that looks like a flag gives no update."""
    assert _parse_m25_payload("ok") == {}


# --- push frames through a real client --------------------------------------


async def _connected_client(fake_s1_server, hass) -> XToolS1Client:
    session = async_get_clientsession(hass)
    client = XToolS1Client(fake_s1_server.host, session, port=fake_s1_server.port)
    await client.connect()
    return client


@pytest.mark.asyncio
async def test_push_m802_sets_lid_detection(fake_s1_server, hass) -> None:
    """``M802 S0`` = enabled, ``M802 S1`` = disabled, garbage = unchanged."""
    client = await _connected_client(fake_s1_server, hass)
    try:
        assert client.state.lid_detection_enabled is None
        await fake_s1_server.push("M802 S0")
        await asyncio.sleep(0.1)
        assert client.state.lid_detection_enabled is True
        await fake_s1_server.push("M802 S1")
        await asyncio.sleep(0.1)
        assert client.state.lid_detection_enabled is False
        await fake_s1_server.push("M802 X")
        await asyncio.sleep(0.1)
        assert client.state.lid_detection_enabled is False
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_push_m25_sets_lid_sensor(fake_s1_server, hass) -> None:
    """An ``M25`` reply fills the raw flags, the sensor value and lid_open."""
    client = await _connected_client(fake_s1_server, hass)
    try:
        await fake_s1_server.push("M25 X1,Y1,Z1,T3,B0")
        await asyncio.sleep(0.1)
    finally:
        await client.disconnect()
    assert client.state.lid_flags_raw == "X1,Y1,Z1,T3,B0"
    assert client.state.lid_sensor_value == 3
    assert client.state.lid_open is True


@pytest.mark.asyncio
async def test_push_m53_lid_events_and_refresh(fake_s1_server, hass) -> None:
    """``M53 B1``/``B0`` flip lid_open and trigger a fresh ``M25`` read."""
    client = await _connected_client(fake_s1_server, hass)
    try:
        await fake_s1_server.push("M53 B1")
        await asyncio.sleep(0.1)
        assert client.state.lid_open is True
        await fake_s1_server.wait_for_received(lambda frames: "M25" in frames)
        await fake_s1_server.push("M53 B0")
        await asyncio.sleep(0.1)
        assert client.state.lid_open is False
        # Other M53 events are not mapped.
        await fake_s1_server.push("M53 D3")
        await asyncio.sleep(0.1)
        assert client.state.lid_open is False
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_request_lid_state_sends_reads(fake_s1_server, hass) -> None:
    """``M25`` always; ``M802`` only when asked for the detection setting."""
    client = await _connected_client(fake_s1_server, hass)
    try:
        await client.request_lid_state(detection=False)
        await fake_s1_server.wait_for_received(lambda frames: "M25" in frames)
        assert "M802" not in fake_s1_server.received
        await client.request_lid_state(detection=True)
        await fake_s1_server.wait_for_received(lambda frames: "M802" in frames)
    finally:
        await client.disconnect()


@pytest.mark.asyncio
async def test_lid_refresh_needs_a_connection(hass) -> None:
    """No refresh task without a WebSocket, and a failed quiet send is swallowed."""
    client = XToolS1Client(MOCK_HOST, async_get_clientsession(hass))
    client._schedule_lid_refresh()
    assert not client._background_tasks
    await client._send_quietly("M25\n")  # not connected: must not raise


# --- coordinator -----------------------------------------------------------


def _coordinator(hass: HomeAssistant, *, connected: bool) -> XToolS1Coordinator:
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=MOCK_SERIAL, data={"host": MOCK_HOST}
    )
    entry.add_to_hass(hass)
    client = MagicMock()
    client.host = MOCK_HOST
    client.connected = connected
    client.state = XToolS1State()
    client.request_lid_state = AsyncMock()
    client.on_state = MagicMock(return_value=lambda: None)
    return XToolS1Coordinator(hass, entry, client)


@pytest.mark.asyncio
async def test_poll_lid_skipped_without_websocket(hass: HomeAssistant) -> None:
    """Nothing is sent while the WebSocket is down."""
    coordinator = _coordinator(hass, connected=False)
    await coordinator._maybe_poll_lid()
    coordinator.client.request_lid_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_poll_lid_reads_detection_when_unknown(hass: HomeAssistant) -> None:
    """An unknown detection setting is read straight away."""
    coordinator = _coordinator(hass, connected=True)
    await coordinator._maybe_poll_lid()
    coordinator.client.request_lid_state.assert_awaited_once_with(detection=True)
    assert coordinator._last_lid_detection_poll > 0


@pytest.mark.asyncio
async def test_poll_lid_sensor_only_when_detection_is_recent(
    hass: HomeAssistant,
) -> None:
    """A known, recently read setting is not asked for again."""
    coordinator = _coordinator(hass, connected=True)
    coordinator.client.state = XToolS1State(lid_detection_enabled=False)
    coordinator._last_lid_detection_poll = time.monotonic()
    await coordinator._maybe_poll_lid()
    coordinator.client.request_lid_state.assert_awaited_once_with(detection=False)


@pytest.mark.asyncio
async def test_poll_lid_swallows_connection_error(hass: HomeAssistant) -> None:
    """A failed send leaves the detection timestamp alone."""
    coordinator = _coordinator(hass, connected=True)
    coordinator.client.request_lid_state = AsyncMock(
        side_effect=XToolS1ConnectionError("x")
    )
    await coordinator._maybe_poll_lid()
    assert coordinator._last_lid_detection_poll is None


@pytest.mark.asyncio
async def test_poll_lid_reads_detection_after_reconnect(hass: HomeAssistant) -> None:
    """A new connection reads the setting again, even when the cached one is
    recent: a short power cycle re-enables lid detection on the laser."""
    coordinator = _coordinator(hass, connected=True)
    coordinator.client.state = XToolS1State(lid_detection_enabled=False)
    coordinator._last_lid_detection_poll = time.monotonic()
    coordinator._note_connected()
    await coordinator._maybe_poll_lid()
    coordinator.client.request_lid_state.assert_awaited_once_with(detection=True)
    coordinator.client.request_lid_state.reset_mock()
    await coordinator._maybe_poll_lid()
    coordinator.client.request_lid_state.assert_awaited_once_with(detection=False)


@pytest.mark.asyncio
async def test_power_off_snapshot_clears_lid_fields(hass: HomeAssistant) -> None:
    """While the laser is off the lid fields are unknown (re-read on connect)."""
    coordinator = _coordinator(hass, connected=False)
    coordinator.client.state = XToolS1State(
        lid_detection_enabled=False,
        lid_flags_raw="X1,Y1,Z1,T0,B0",
        lid_sensor_value=0,
        lid_open=False,
    )
    snap = coordinator._power_off_snapshot()
    assert snap.lid_detection_enabled is None
    assert snap.lid_flags_raw is None
    assert snap.lid_sensor_value is None
    assert snap.lid_open is None


# --- entities ---------------------------------------------------------------


def test_lid_entity_value_functions() -> None:
    """The three lid entities read their state fields (None stays None)."""
    binary = {d.key: d for d in BINARY_SENSOR_DESCRIPTIONS}
    sensor = {d.key: d for d in SENSOR_DESCRIPTIONS}
    state = XToolS1State(lid_detection_enabled=False, lid_open=True, lid_sensor_value=3)
    assert binary[BINARY_SENSOR_LID_DETECTION].is_on_fn(state) is False
    assert binary[BINARY_SENSOR_LID].is_on_fn(state) is True
    assert sensor[SENSOR_LID_SENSOR].value_fn(state) == 3
    empty = XToolS1State()
    assert binary[BINARY_SENSOR_LID_DETECTION].is_on_fn(empty) is None
    assert binary[BINARY_SENSOR_LID].is_on_fn(empty) is None
    assert sensor[SENSOR_LID_SENSOR].value_fn(empty) is None
