"""Tests for how C4Websocket sets up SSL and sessions, and how it reconnects."""

import asyncio
import ssl
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
import pytest_asyncio
import socketio_v4

from pyControl4 import websocket
from pyControl4.error_handling import C4Exception
from pyControl4.websocket import C4Websocket


@pytest_asyncio.fixture
async def session():
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(ssl=False)
    ) as caller_session:
        yield caller_session


@pytest.fixture
def clients(monkeypatch):
    """Fakes socket.io connections and removes the delay between attempts.

    Returns the clients that tried to connect. Add errors to `clients.errors` to
    make the next attempts fail.
    """
    monkeypatch.setattr(websocket, "_RECONNECT_DELAY", 0)

    class Clients(list):
        errors: list = []

    connected = Clients()

    async def connect(self, *args, **kwargs):
        connected.append(self)
        if connected.errors:
            raise connected.errors.pop(0)

    monkeypatch.setattr(socketio_v4.AsyncClient, "connect", connect)
    monkeypatch.setattr(socketio_v4.AsyncClient, "disconnect", AsyncMock())
    return connected


async def _lose_connection(ws):
    """Does what socket.io does when the connection drops."""
    await ws._sio.namespace_handlers["/"].on_disconnect()


async def _close_sessions(clients):
    for client in clients:
        await client.eio.http.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("use_session", [True, False])
async def test_connection_uses_connector_ssl_configuration(session, use_session):
    """engineio connects with a session of its own, leaves SSL to that session's
    connector, and never creates an SSLContext in the event loop."""
    attempts = []

    async def ws_connect(self, *args, **kwargs):
        attempts.append((self, self.connector, kwargs))
        raise aiohttp.ClientConnectionError("refused")

    ws = C4Websocket("192.0.2.1", session if use_session else None)
    with patch.object(aiohttp.ClientSession, "ws_connect", ws_connect), patch.object(
        ssl, "create_default_context"
    ) as create_default_context:
        with pytest.raises(socketio_v4.exceptions.ConnectionError):
            await ws.sio_connect("test-token")

    [(used_session, connector, kwargs)] = attempts
    assert used_session is not session
    assert (connector is session.connector) == use_session
    assert connector._ssl is False
    assert "ssl" not in kwargs
    create_default_context.assert_not_called()
    # The failed attempt is cleaned up without closing anything of the caller's.
    assert used_session.closed
    assert not session.closed
    assert not session.connector.closed


@pytest.mark.asyncio
async def test_reconnects_with_new_client_and_session(session, clients):
    """After losing the connection, every attempt uses a new client and a new
    session on the caller's connector, until one succeeds."""
    ws = C4Websocket("192.0.2.1", session)
    await ws.sio_connect("test-token")
    clients.errors = [socketio_v4.exceptions.ConnectionError("offline")] * 2

    await _lose_connection(ws)
    await asyncio.wait_for(ws._reconnect_task, 5)

    assert len(clients) == 4
    assert len({id(client) for client in clients}) == 4
    assert len({id(client.eio.http) for client in clients}) == 4
    assert ws._sio is clients[-1]
    assert clients[-1].eio.http.connector is session.connector
    assert [client.eio.http.closed for client in clients[1:]] == [True, True, False]
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_reconnects_if_disconnect_callback_raises(session, clients):
    """An error in the caller's callback doesn't stop the reconnect."""
    callback = AsyncMock(side_effect=RuntimeError("boom"))
    ws = C4Websocket("192.0.2.1", session, disconnect_callback=callback)
    await ws.sio_connect("test-token")

    with pytest.raises(RuntimeError):
        await _lose_connection(ws)
    await asyncio.wait_for(ws._reconnect_task, 5)

    callback.assert_awaited_once()
    assert len(clients) == 2
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_reconnect_waits_for_disconnect_callback(session, clients):
    """A slow disconnect callback finishes before the reconnect starts, so it
    can't undo what the connect callback does."""
    attempts_during_callback = []

    async def callback():
        await asyncio.sleep(0.05)
        attempts_during_callback.append(len(clients))

    ws = C4Websocket("192.0.2.1", session, disconnect_callback=callback)
    await ws.sio_connect("test-token")

    await _lose_connection(ws)
    await asyncio.wait_for(ws._reconnect_task, 5)

    assert attempts_during_callback == [1]
    assert len(clients) == 2
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_disconnect_in_disconnect_callback(session, clients):
    """Calling sio_disconnect() in the disconnect callback prevents the
    reconnect."""

    async def callback():
        await ws.sio_disconnect()

    ws = C4Websocket("192.0.2.1", session, disconnect_callback=callback)
    await ws.sio_connect("test-token")

    await _lose_connection(ws)

    assert ws._reconnect_task is None
    assert len(clients) == 1
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_disconnect_stops_reconnecting(session, clients, monkeypatch):
    """sio_disconnect() returns promptly and stops a pending reconnect."""
    ws = C4Websocket("192.0.2.1", session)
    await ws.sio_connect("test-token")
    monkeypatch.setattr(websocket, "_RECONNECT_DELAY", 60)
    await _lose_connection(ws)
    reconnect_task = ws._reconnect_task

    await asyncio.wait_for(ws.sio_disconnect(), 1)
    await asyncio.wait([reconnect_task], timeout=1)

    assert reconnect_task.cancelled()
    assert len(clients) == 1
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_explicit_disconnect_does_not_reconnect(session, clients):
    """The disconnect event that follows sio_disconnect() is not treated as a
    lost connection."""
    ws = C4Websocket("192.0.2.1", session)
    await ws.sio_connect("test-token")
    namespace = ws._sio.namespace_handlers["/"]

    await ws.sio_disconnect()
    await namespace.on_disconnect()

    assert ws._reconnect_task is None
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_disconnect_while_connecting(session, monkeypatch):
    """A connection that completes after sio_disconnect() is closed again."""
    started, finish = asyncio.Event(), asyncio.Event()

    async def connect(self, *args, **kwargs):
        started.set()
        await finish.wait()

    disconnect = AsyncMock()
    monkeypatch.setattr(socketio_v4.AsyncClient, "connect", connect)
    monkeypatch.setattr(socketio_v4.AsyncClient, "disconnect", disconnect)
    ws = C4Websocket("192.0.2.1", session)
    attempt = asyncio.create_task(ws.sio_connect("test-token"))
    await started.wait()
    client = ws._sio

    await ws.sio_disconnect()
    finish.set()
    await attempt

    assert disconnect.await_count == 2
    assert ws._sio is None
    await client.eio.http.close()


@pytest.fixture
def subscribe(monkeypatch):
    """Fakes the subscription request. It succeeds unless given a side effect."""
    mock = AsyncMock()
    monkeypatch.setattr(websocket._C4DirectorNamespace, "_subscribe", mock)
    monkeypatch.setattr(websocket._C4DirectorNamespace, "emit", AsyncMock())
    return mock


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.TimeoutError(), C4Exception("busy")])
async def test_reconnects_if_subscription_fails(
    session, clients, subscribe, caplog, error
):
    """Without a subscription no updates arrive, so it counts as a lost
    connection. The error's message can contain the token, so it isn't logged."""
    callback = AsyncMock()
    subscribe.side_effect = error
    ws = C4Websocket("192.0.2.1", session, disconnect_callback=callback)
    await ws.sio_connect("test-token")
    client = ws._sio

    await client.namespace_handlers["/"].trigger_event("clientId", "client")
    await asyncio.wait_for(ws._reconnect_task, 5)

    client.disconnect.assert_awaited_once()
    callback.assert_awaited_once()
    assert len(clients) == 2
    assert type(error).__name__ in caplog.text
    assert "busy" not in caplog.text
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_lost_connection_is_handled_once(session, clients, subscribe):
    """A dropped connection that also makes the subscription fail only causes one
    disconnect callback and one reconnect."""
    callback = AsyncMock()
    ws = C4Websocket("192.0.2.1", session, disconnect_callback=callback)
    await ws.sio_connect("test-token")
    namespace = ws._sio.namespace_handlers["/"]

    async def drop_connection(client_id):
        await namespace.on_disconnect()
        raise aiohttp.ClientConnectionError

    subscribe.side_effect = drop_connection
    await namespace.trigger_event("clientId", "client")
    await asyncio.wait_for(ws._reconnect_task, 5)

    callback.assert_awaited_once()
    assert len(clients) == 2
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_disconnect_while_subscribing(session, clients, subscribe):
    """A subscription that fails after sio_disconnect() is ignored."""
    callback = AsyncMock()
    ws = C4Websocket("192.0.2.1", session, disconnect_callback=callback)
    await ws.sio_connect("test-token")
    namespace = ws._sio.namespace_handlers["/"]

    async def disconnect(client_id):
        await ws.sio_disconnect()
        raise aiohttp.ClientConnectionError

    subscribe.side_effect = disconnect
    await namespace.trigger_event("clientId", "client")

    callback.assert_not_awaited()
    assert ws._reconnect_task is None
    assert len(clients) == 1
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_callbacks_follow_subscription(session, clients, subscribe):
    """connect_callback runs once updates can arrive, not when the WebSocket opens,
    and disconnect_callback runs once per outage, however many attempts fail."""
    events = []

    async def connect_callback():
        events.append("connect")

    async def disconnect_callback():
        events.append("disconnect")

    async def subscribe_attempt():
        namespace = ws._sio.namespace_handlers["/"]
        await namespace.trigger_event("connect")
        await namespace.trigger_event("clientId", "client")

    ws = C4Websocket("192.0.2.1", session, connect_callback, disconnect_callback)
    await ws.sio_connect("test-token")
    await ws._sio.namespace_handlers["/"].trigger_event("connect")
    assert events == []
    await subscribe_attempt()
    assert events == ["connect"]

    await _lose_connection(ws)
    await asyncio.wait_for(ws._reconnect_task, 5)
    subscribe.side_effect = C4Exception("busy")
    for _ in range(3):
        await subscribe_attempt()
        await asyncio.wait_for(ws._reconnect_task, 5)
    assert events == ["connect", "disconnect"]

    subscribe.side_effect = None
    await subscribe_attempt()
    assert events == ["connect", "disconnect", "connect"]

    await _lose_connection(ws)
    await asyncio.wait_for(ws._reconnect_task, 5)
    assert events == ["connect", "disconnect", "connect", "disconnect"]
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_no_connect_callback_after_disconnect(session, clients, subscribe):
    """A subscription that succeeds after sio_disconnect() isn't reported."""
    callback = AsyncMock()
    ws = C4Websocket("192.0.2.1", session, connect_callback=callback)
    await ws.sio_connect("test-token")
    namespace = ws._sio.namespace_handlers["/"]

    async def disconnect(client_id):
        await ws.sio_disconnect()

    subscribe.side_effect = disconnect
    await namespace.trigger_event("clientId", "client")

    callback.assert_not_awaited()
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_connect_callback_error_keeps_connection(session, clients, subscribe):
    """An error in connect_callback isn't mistaken for a failed subscription."""
    callback = AsyncMock(side_effect=RuntimeError("boom"))
    ws = C4Websocket("192.0.2.1", session, connect_callback=callback)
    await ws.sio_connect("test-token")

    with pytest.raises(RuntimeError):
        await ws._sio.namespace_handlers["/"].trigger_event("clientId", "client")

    assert ws._reconnect_task is None
    assert len(clients) == 1
    await _close_sessions(clients)


@pytest.mark.asyncio
async def test_reconnect_delay_grows_until_subscribed(
    session, clients, subscribe, monkeypatch
):
    """Connecting isn't enough to reset the delay, only subscribing is."""
    monkeypatch.setattr(websocket, "_RECONNECT_DELAY", 0.001)
    monkeypatch.setattr(websocket, "_RECONNECT_DELAY_MAX", 0.004)
    subscribe.side_effect = C4Exception("busy")
    ws = C4Websocket("192.0.2.1", session)
    await ws.sio_connect("test-token")

    delays = []
    for _ in range(4):
        delays.append(ws._reconnect_delay)
        await ws._sio.namespace_handlers["/"].trigger_event("clientId", "client")
        await asyncio.wait_for(ws._reconnect_task, 5)
    assert delays == [0.001, 0.002, 0.004, 0.004]

    subscribe.side_effect = None
    await ws._sio.namespace_handlers["/"].trigger_event("clientId", "client")
    assert ws._reconnect_delay == 0.001
    await _close_sessions(clients)
