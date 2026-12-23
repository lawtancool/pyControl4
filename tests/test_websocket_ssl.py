"""Tests for SSL context passthrough and reconnecting in C4Websocket."""

import asyncio
from unittest.mock import patch

import aiohttp
import pytest
import pytest_asyncio
import socketio_v4

from pyControl4.websocket import C4Websocket


class FakeDirector:
    """Stands in for `aiohttp.ClientSession.ws_connect`. Refuses every attempt, and
    records its session, connector and arguments."""

    def __init__(self):
        self.sessions = []
        self.connectors = []
        self.kwargs = []

    async def refuse(self, session, *args, **kwargs):
        self.sessions.append(session)
        self.connectors.append(session.connector)
        self.kwargs.append(kwargs)
        raise aiohttp.ClientConnectionError("refused")


@pytest.fixture
def director():
    fake = FakeDirector()

    async def ws_connect(session, *args, **kwargs):
        return await fake.refuse(session, *args, **kwargs)

    with patch.object(aiohttp.ClientSession, "ws_connect", ws_connect):
        yield fake


@pytest_asyncio.fixture
async def session():
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(ssl=False)
    ) as caller_session:
        yield caller_session


async def _connect_refused(ws):
    with pytest.raises(socketio_v4.exceptions.ConnectionError):
        await ws.sio_connect("test-token")


@pytest.mark.asyncio
async def test_sio_connect_without_session(director):
    """Without a session, engineio connects with its own no-verify SSLContext."""
    ws = C4Websocket("192.168.1.1")
    await _connect_refused(ws)

    assert ws._sio.eio.ssl_verify is False
    assert director.kwargs[0]["ssl"].check_hostname is False


@pytest.mark.asyncio
async def test_sio_connect_with_session(director, session):
    """With a session, engineio gets its own session that shares the caller's
    connector, and doesn't override the connector's SSL configuration."""
    ws = C4Websocket("192.168.1.1", session_no_verify_ssl=session)
    await _connect_refused(ws)

    assert director.sessions[0] is not session
    assert director.connectors == [session.connector]
    assert "ssl" not in director.kwargs[0]


@pytest.mark.asyncio
async def test_reconnect_uses_callers_connector(director, session):
    """Every reconnect attempt keeps using the caller's connector, although
    engineio closes its session when the connection is lost."""
    ws = C4Websocket("192.168.1.1", session_no_verify_ssl=session)
    await _connect_refused(ws)
    sio = ws._sio
    sio.reconnection_delay = 0
    sio.randomization_factor = 0
    sio.reconnection_attempts = 3
    sio.eio._reset()  # What engineio does when the connection is lost

    await asyncio.wait_for(sio._handle_reconnect(), 5)

    assert director.connectors == [session.connector] * 4
    assert all(s.closed for s in director.sessions)
    assert not session.closed
    assert not session.connector.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [0, 0.05])
async def test_disconnect_stops_pending_reconnect(director, session, wait):
    """sio_disconnect() returns promptly and stops the reconnect loop, whether
    or not the loop has started waiting."""
    ws = C4Websocket("192.168.1.1", session_no_verify_ssl=session)
    await _connect_refused(ws)
    sio = ws._sio
    sio.reconnection_delay = 0.2
    sio.randomization_factor = 0
    reconnect = asyncio.create_task(sio._handle_reconnect())
    if wait:
        await asyncio.sleep(wait)

    await asyncio.wait_for(ws.sio_disconnect(), 1)
    await asyncio.wait_for(reconnect, 5)

    assert len(director.sessions) == 1


@pytest.mark.asyncio
async def test_disconnect_during_reconnect_attempt(session):
    """A reconnect that succeeds after sio_disconnect() is closed again."""
    ws = C4Websocket("192.168.1.1", session_no_verify_ssl=session)
    started, finish = asyncio.Event(), asyncio.Event()
    disconnects = []

    async def connect(self, *args, **kwargs):
        started.set()
        await finish.wait()

    async def disconnect(self):
        disconnects.append(self)

    with patch.object(socketio_v4.AsyncClient, "connect", connect), patch.object(
        socketio_v4.AsyncClient, "disconnect", disconnect
    ):
        attempt = asyncio.create_task(ws.sio_connect("test-token"))
        await started.wait()
        await ws.sio_disconnect()
        finish.set()
        await attempt
        assert len(disconnects) == 2
        await ws._sio._close_http_session()
