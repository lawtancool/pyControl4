"""Tests for pyControl4 audit fixes and new Director/Room/Websocket capabilities."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import socketio_v4

from pyControl4 import parse_c4_bool
from pyControl4.alarm import C4ContactSensor, C4SecurityPanel
from pyControl4.blind import C4Blind
from pyControl4.director import C4Director
from pyControl4.error_handling import (
    C4Exception,
    NotFound,
    Unauthorized,
    check_response_for_error,
)
from pyControl4.fan import C4Fan
from pyControl4.light import C4Light
from pyControl4.relay import C4Relay
from pyControl4.room import C4Room
from pyControl4.websocket import C4Websocket, _C4DirectorNamespace


# --- Error handling: HTML / status / empty / list ---


def test_html_404_os2_ui_configuration_raises_not_found():
    """OS 2.x Express HTML 404 page raises NotFound instead of ExpatError."""
    html = (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n"
        "<meta charset=\"utf-8\">\n<title>Error</title>\n</head>\n"
        "<body>\n<pre>Cannot GET /api/v1/agents/ui_configuration</pre>\n"
        "</body>\n</html>"
    )
    with pytest.raises(NotFound):
        check_response_for_error(html, status=404)
    # Even without explicit status, Express "Cannot GET" HTML raises NotFound
    with pytest.raises(NotFound):
        check_response_for_error(html)


def test_html_401_raises_unauthorized():
    with pytest.raises(Unauthorized):
        check_response_for_error("<html><body>Unauthorized</body></html>", status=401)


def test_empty_response_ok_vs_404():
    check_response_for_error("", status=200)
    with pytest.raises(NotFound):
        check_response_for_error("", status=404)


def test_plain_text_500_raises_c4exception():
    with pytest.raises(C4Exception):
        check_response_for_error("Internal Server Error", status=500)


def test_json_list_does_not_raise():
    check_response_for_error("[]", status=200)
    check_response_for_error('[{"id": 1}]', status=200)


# --- parse_c4_bool and entity boolean getters ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("Undefined", None),
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        ("1", True),
        ("0", False),
        ("true", True),
        ("True", True),
        ("false", False),
        ("False", False),
        ("yes", True),
        ("no", False),
        ("", False),
    ],
)
def test_parse_c4_bool(raw, expected):
    assert parse_c4_bool(raw) is expected


@pytest.mark.asyncio
async def test_entity_boolean_getters_handle_string_zero():
    """Regression: bool('0') previously returned True across entity classes."""
    director = MagicMock(spec=C4Director)
    director.get_item_variable_value = AsyncMock(return_value="0")

    assert await C4Light(director, 1).get_state() is False
    assert await C4Blind(director, 2).get_open() is False
    assert await C4Blind(director, 2).get_fully_closed() is False
    assert await C4Fan(director, 3).get_state() is False
    assert await C4SecurityPanel(director, 4).get_alarm_state() is False
    assert await C4ContactSensor(director, 5).get_contact_state() is False
    assert await C4Relay(director, 6).get_relay_state_verified() is False
    assert await C4Room(director, 7).is_on() is False
    assert await C4Room(director, 7).is_muted() is False

    director.get_item_variable_value = AsyncMock(return_value="1")
    assert await C4Light(director, 1).get_state() is True
    assert await C4ContactSensor(director, 5).get_contact_state() is True
    assert await C4Room(director, 7).is_on() is True

    director.get_item_variable_value = AsyncMock(return_value=None)
    assert await C4Light(director, 1).get_state() is None


@pytest.mark.asyncio
async def test_security_panel_get_arm_types_supports_arm_states():
    director = MagicMock(spec=C4Director)
    director.get_item_info = AsyncMock(
        return_value=[
            {
                "id": 305,
                "capabilities": {
                    "arm_states": "Full Arm,Part Arm 1,Part Arm 2,Part Arm 3"
                },
            }
        ]
    )
    panel = C4SecurityPanel(director, 305)
    assert await panel.get_arm_types() == [
        "Full Arm",
        "Part Arm 1",
        "Part Arm 2",
        "Part Arm 3",
    ]


# --- C4Director new helpers ---


@pytest.mark.asyncio
async def test_director_get_item_variable_values():
    director = C4Director("192.0.2.10", "tok")
    director.send_get_request = AsyncMock(
        return_value=json.dumps(
            [
                {"varName": "POWER_STATE", "value": 1},
                {"varName": "CURRENT_VOLUME", "value": 35},
                {"varName": "UNKNOWN", "value": "Undefined"},
            ]
        )
    )
    vals = await director.get_item_variable_values(
        27, ["POWER_STATE", "CURRENT_VOLUME", "UNKNOWN"]
    )
    assert vals == {"POWER_STATE": 1, "CURRENT_VOLUME": 35, "UNKNOWN": None}


@pytest.mark.asyncio
async def test_director_os2_media_and_agents_helpers():
    director = C4Director("192.0.2.10", "tok")

    async def fake_get(uri: str) -> str:
        if uri == "/api/v1/locations/rooms/27/media":
            return json.dumps(
                {
                    "watch_devices": {"visible": [{"id": 34}]},
                    "listen_devices": {"visible": []},
                }
            )
        if uri == "/api/v1/agents":
            return json.dumps([{"id": 3, "name": "Advanced Lighting"}])
        if uri == "/api/v1/agents/custom_buttons":
            return json.dumps([{"id": 100111, "name": "Reset", "roomId": 27}])
        if uri == "/api/v1/agents/advanced_lighting":
            return json.dumps([{"sceneId": 1, "name": "Movie"}])
        raise AssertionError(f"Unexpected URI {uri}")

    director.send_get_request = AsyncMock(side_effect=fake_get)
    director.send_post_request = AsyncMock(return_value="{}")

    media = await C4Room(director, 27).get_media()
    assert media["watch_devices"]["visible"][0]["id"] == 34
    assert (await director.get_agents())[0]["name"] == "Advanced Lighting"
    assert (await director.get_custom_buttons())[0]["id"] == 100111
    assert (await director.get_advanced_lighting_scenes())[0]["name"] == "Movie"

    await director.send_item_command(86, "Press", {"Button ID": 1})
    director.send_post_request.assert_awaited_once_with(
        "/api/v1/items/86/commands", "Press", {"Button ID": 1}, is_async=True
    )


# --- C4Websocket fixes ---


@pytest.mark.asyncio
async def test_ws_connect_callback_fires_after_subscription():
    connect_cb = AsyncMock()
    disconnect_cb = AsyncMock()
    data_cb = AsyncMock()

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.text = AsyncMock(return_value='{"subscriptionId": "sub-123"}')
    mock_resp.json = AsyncMock(return_value={"subscriptionId": "sub-123"})

    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=mock_resp)
    cm.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.get = MagicMock(return_value=cm)

    tokens = ["initial-token"]
    ns = _C4DirectorNamespace(
        "/",
        url="https://192.0.2.10",
        token="initial-token",
        token_getter=lambda: tokens[0],
        callback=data_cb,
        session=mock_session,
        connect_callback=connect_cb,
        disconnect_callback=disconnect_cb,
    )
    ns.emit = AsyncMock()

    # Raw socket connect must NOT fire connect_callback yet
    await ns.on_connect()
    connect_cb.assert_not_awaited()

    # Rotate token before clientId arrives
    tokens[0] = "rotated-token"
    await ns.on_clientId("client-abc")

    # Verify latest token was used and connect_callback fired after startSubscription
    mock_session.get.assert_called_once_with(
        "https://192.0.2.10/api/v1/items/datatoui",
        params={"JWT": "rotated-token", "SubscriptionClient": "client-abc"},
    )
    ns.emit.assert_any_await("startSubscription", "sub-123")
    connect_cb.assert_awaited_once()


@pytest.mark.asyncio
async def test_ws_sio_connect_failure_closes_http_session():
    mock_session = MagicMock()
    mock_session.connector = MagicMock()
    ws = C4Websocket("192.0.2.10", session_no_verify_ssl=mock_session)

    mock_http_session = MagicMock()
    mock_http_session.closed = False
    mock_http_session.close = AsyncMock()

    with (
        patch.object(aiohttp, "ClientSession", return_value=mock_http_session),
        patch.object(socketio_v4.AsyncClient, "__init__", return_value=None),
        patch.object(socketio_v4.AsyncClient, "register_namespace"),
        patch.object(
            socketio_v4.AsyncClient,
            "connect",
            new_callable=AsyncMock,
            side_effect=RuntimeError("boom"),
        ),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            await ws.sio_connect("tok")

    mock_http_session.close.assert_awaited_once()
    assert ws._sio is None


@pytest.mark.asyncio
async def test_ws_sio_disconnect_cancels_reconnect_task():
    ws = C4Websocket("192.0.2.10")
    sio = socketio_v4.AsyncClient()
    sio.reconnection = True
    sio.disconnect = AsyncMock()

    async def forever():
        await asyncio.sleep(60)

    task = asyncio.create_task(forever())
    sio._reconnect_task = task
    ws._sio = sio

    await ws.sio_disconnect()

    assert sio.reconnection is False
    assert task.cancelled()
    sio.disconnect.assert_awaited_once()
    assert ws._sio is None


@pytest.mark.asyncio
async def test_ws_callback_handles_list_of_messages():
    ws = C4Websocket("192.0.2.10")
    received = []

    async def cb(dev_id, msg):
        received.append((dev_id, msg))

    ws.add_item_callback(304, cb)
    await ws._callback([{"iddevice": 304, "a": 1}, {"iddevice": 304, "a": 2}])
    assert received == [
        (304, {"iddevice": 304, "a": 1}),
        (304, {"iddevice": 304, "a": 2}),
    ]
