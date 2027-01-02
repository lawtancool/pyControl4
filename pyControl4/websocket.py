"""Handles Websocket connections to a Control4 Director, allowing for real-time
updates using callbacks.
"""

from __future__ import annotations

from typing import Any, Callable
from functools import partial
from types import MappingProxyType

import aiohttp
import asyncio
import random
import socketio_v4 as socketio  # type: ignore[import-untyped]
import logging

from .error_handling import check_response_for_error

_LOGGER = logging.getLogger(__name__)

_NAMESPACE_URI = "/api/v1/items/datatoui"
_PROBE_MESSAGE = "2probe"
_STATUS_ACK_MESSAGE = "2"
# Seconds to wait before reconnecting. Doubles after each attempt, up to the maximum,
# until a subscription succeeds.
_RECONNECT_DELAY = 1.0
_RECONNECT_DELAY_MAX = 5.0


class _C4DirectorNamespace(socketio.AsyncClientNamespace):  # type: ignore[misc]
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.url: str = kwargs.pop("url")
        self.token: str = kwargs.pop("token")
        self.callback: Callable[..., Any] = kwargs.pop("callback")
        self.session: aiohttp.ClientSession | None = kwargs.pop("session")
        self.connect_callback: Callable[..., Any] | None = kwargs.pop(
            "connect_callback"
        )
        self.disconnect_callback: Callable[..., Any] | None = kwargs.pop(
            "disconnect_callback"
        )
        super().__init__(*args, **kwargs)
        self.uri = _NAMESPACE_URI
        self.subscription_id: str | None = None
        self.connected: bool = False

    async def on_connect(self) -> None:
        _LOGGER.debug("Control4 Director socket.io connection established!")

    async def on_disconnect(self) -> None:
        self.connected = False
        self.subscription_id = None
        _LOGGER.debug("Control4 Director socket.io disconnected.")
        if self.disconnect_callback is not None:
            await self.disconnect_callback()

    async def trigger_event(self, event: str, *args: Any) -> None:
        if event == "subscribe":
            await self.on_subscribe(*args)
        elif event == "connect":
            await self.on_connect()
        elif event == "disconnect":
            await self.on_disconnect()
        elif event == "clientId":
            await self.on_clientId(*args)
        elif event == self.subscription_id:
            msg = args[0]
            if "status" in msg:
                _LOGGER.debug(f'Status message received from Director: {msg["status"]}')
                await self.emit(_STATUS_ACK_MESSAGE)
            else:
                await self.callback(args[0])

    async def on_clientId(self, client_id: str) -> None:
        await self.emit(_PROBE_MESSAGE)
        if not self.connected and not self.subscription_id:
            try:
                await self._subscribe(client_id)
            except Exception as exc:
                # Only log the type, since the message can contain the token.
                _LOGGER.warning(
                    "Subscribing to Control4 Director updates failed (%s), "
                    "reconnecting",
                    type(exc).__name__,
                )
                # No updates arrive without a subscription, so treat this as a
                # lost connection.
                await self.disconnect()
                # socket.io doesn't do this when we are the one to disconnect
                await self.on_disconnect()
            else:
                if self.connect_callback is not None:
                    await self.connect_callback()

    async def _subscribe(self, client_id: str) -> None:
        _LOGGER.debug("Fetching subscriptionID from Control4")
        session = self.session or aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=False)
        )
        try:
            async with asyncio.timeout(10):
                async with session.get(
                    self.url + self.uri,
                    params={"JWT": self.token, "SubscriptionClient": client_id},
                ) as resp:
                    check_response_for_error(await resp.text(), resp.status)
                    data = await resp.json()
                    subscription_id = data.get("subscriptionId")
                    if subscription_id is None:
                        raise ValueError(
                            "Failed to get subscription ID from Control4 Director"
                        )
                    self.connected = True
                    self.subscription_id = subscription_id
                    await self.emit("startSubscription", self.subscription_id)
        finally:
            if self.session is None:
                await session.close()

    async def on_subscribe(self, message: Any) -> None:
        pass


class C4Websocket:
    def __init__(
        self,
        ip: str,
        session_no_verify_ssl: aiohttp.ClientSession | None = None,
        connect_callback: Callable[..., Any] | None = None,
        disconnect_callback: Callable[..., Any] | None = None,
    ):
        """Creates a Control4 Websocket object.

        Parameters:
            `ip` - The IP address of the Control4 Director/Controller.

            `session_no_verify_ssl` - (Optional) Allows the use of an
                        `aiohttp.ClientSession` object
                        for all network requests. This
                        session will not be closed by the library.
                        If not provided, the library will open and
                        close its own `ClientSession`s as needed.
                        This session is also passed to the underlying
                        socketio/engineio client to avoid blocking
                        `ssl.create_default_context()` calls inside
                        the event loop.

            `connect_callback` - (Optional) An async callback, called without
                arguments when the Websocket connection is opened, or
                reconnected after a network error, and the Director has
                accepted the subscription to updates.

            `disconnect_callback` - (Optional) An async callback, called without
                arguments when the Websocket connection is lost due to a
                network error, or when subscribing to updates fails. It is
                called once, however many attempts it takes to reconnect. It is
                not called after `sio_disconnect()`.
        """
        self.base_url: str = f"https://{ip}"
        self.wss_url: str = f"wss://{ip}"
        self.session: aiohttp.ClientSession | None = session_no_verify_ssl
        self.connect_callback: Callable[..., Any] | None = connect_callback
        self.disconnect_callback: Callable[..., Any] | None = disconnect_callback

        self._item_callbacks: dict[int, list[Callable[..., Any]]] = dict()
        self._sio: socketio.AsyncClient | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_delay = _RECONNECT_DELAY
        # Whether self._sio has lost its connection
        self._connection_lost = False
        # Whether disconnect_callback has been called since the last connect_callback
        self._disconnect_reported = False

    @property
    def item_callbacks(self) -> MappingProxyType[int, list[Callable[..., Any]]]:
        """Returns a read-only view of registered item ids (key) and their
        callbacks (value). Use add_item_callback() or remove_item_callback()
        to modify callbacks.
        """
        return MappingProxyType(self._item_callbacks)

    def add_item_callback(self, item_id: int, callback: Callable[..., Any]) -> None:
        """Register a callback to receive updates about an item.
        Parameters:
            `item_id` - The Control4 item ID.
            `callback` - The callback to be called when an update is received
                for the provided item id.
        """
        _LOGGER.debug("Subscribing to updates for item id: %s", item_id)

        if item_id not in self._item_callbacks:
            self._item_callbacks[item_id] = []

        # Avoid duplicates
        if callback not in self._item_callbacks[item_id]:
            self._item_callbacks[item_id].append(callback)

    def remove_item_callback(
        self, item_id: int, callback: Callable[..., Any] | None = None
    ) -> None:
        """Unregister callback(s) for an item.
        Parameters:
            `item_id` - The Control4 item ID.
            `callback` - (Optional) Specific callback to remove. If None,
                removes all callbacks for this item_id.
        """
        if item_id not in self._item_callbacks:
            return

        if callback is None:
            # Remove all callbacks for this item_id
            del self._item_callbacks[item_id]
        else:
            # Remove a specific callback
            try:
                self._item_callbacks[item_id].remove(callback)
                # If no more callbacks, remove the entry
                if not self._item_callbacks[item_id]:
                    del self._item_callbacks[item_id]
            except ValueError:
                pass

    async def sio_connect(self, director_bearer_token: str) -> None:
        """Start WebSockets connection and listen, using the provided
        director_bearer_token to authenticate with the Control4 Director. If a
        connection already exists, it will be disconnected and a new connection
        will be created.

        This function should be called using a new token every 86400 seconds (the
        expiry time of the director tokens), otherwise the Control4 Director will
        stop sending WebSocket messages.

        Parameters:
            `director_bearer_token` - The bearer token used to authenticate
                with the Director. See
                `pyControl4.account.C4Account.get_director_bearer_token`
                for how to get this.
        """
        # Disconnect previous sio object
        await self.sio_disconnect()
        self._reconnect_delay = _RECONNECT_DELAY
        await self._open(director_bearer_token)

    async def _open(self, director_bearer_token: str) -> None:
        """Connects using a new socket.io client and session. If the connection
        is lost later, `_reconnect` does the same again.
        """
        # engineio closes the session it is given, so give it one that only
        # borrows the caller's connector.
        if self.session is not None:
            http_session = aiohttp.ClientSession(
                connector=self.session.connector, connector_owner=False
            )
        else:
            http_session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=False)
            )
        # ssl_verify=True makes engineio use the connector's SSL configuration
        # instead of creating an SSLContext in the event loop. socket.io's own
        # reconnection is off because it would replace our session with one that
        # rejects the Director's self-signed certificate.
        sio = socketio.AsyncClient(
            reconnection=False, ssl_verify=True, http_session=http_session
        )

        sio.register_namespace(
            _C4DirectorNamespace(
                token=director_bearer_token,
                url=self.base_url,
                callback=self._callback,
                session=self.session,
                connect_callback=partial(self._on_subscribed, sio),
                disconnect_callback=partial(
                    self._on_connection_lost, sio, director_bearer_token
                ),
            )
        )
        self._sio = sio
        self._connection_lost = False
        try:
            await sio.connect(
                self.wss_url,
                transports=["websocket"],
                headers={"JWT": director_bearer_token},
            )
        except BaseException:
            if self._sio is sio:
                self._sio = None
            await http_session.close()
            raise
        if self._sio is not sio:  # Disconnected while connecting
            await sio.disconnect()

    async def _on_subscribed(self, sio: socketio.AsyncClient) -> None:
        if self._sio is not sio or self._connection_lost:
            return
        self._reconnect_delay = _RECONNECT_DELAY
        self._disconnect_reported = False
        if self.connect_callback is not None:
            await self.connect_callback()

    async def _on_connection_lost(
        self, sio: socketio.AsyncClient, director_bearer_token: str
    ) -> None:
        # Ignore this if sio_disconnect() was called, which clears self._sio, or if
        # it was already handled: a dropped connection can also make the
        # subscription fail.
        if self._sio is not sio or self._connection_lost:
            return
        self._connection_lost = True
        try:
            # Only once per outage, not for every failed subscription.
            if not self._disconnect_reported:
                self._disconnect_reported = True
                if self.disconnect_callback is not None:
                    await self.disconnect_callback()
        finally:
            # Reconnect only once the callback is done, so that it can't overlap
            # with connect_callback. The callback can call sio_disconnect(), so
            # check again.
            if self._sio is sio:
                self._reconnect_task = asyncio.create_task(
                    self._reconnect(director_bearer_token)
                )

    async def _reconnect(self, director_bearer_token: str) -> None:
        """Retries until connected. Cancelled by sio_disconnect()."""
        while True:
            delay = self._reconnect_delay
            self._reconnect_delay = min(delay * 2, _RECONNECT_DELAY_MAX)
            await asyncio.sleep(delay * random.uniform(0.5, 1.5))
            try:
                await self._open(director_bearer_token)
                return
            except Exception as exc:
                _LOGGER.debug("Reconnecting to Control4 Director failed: %s", exc)

    async def sio_disconnect(self) -> None:
        """Disconnects the WebSockets connection, if it has been created, and
        stops any attempts to reconnect.
        """
        task, self._reconnect_task = self._reconnect_task, None
        if task is not None:
            task.cancel()
        sio, self._sio = self._sio, None
        if sio is not None:
            await sio.disconnect()

    async def _callback(self, message: Any) -> None:
        if "status" in message:
            _LOGGER.debug(f'Subscription {message["status"]}')
            return
        if isinstance(message, list):
            for m in message:
                await self._process_message(m)
        else:
            await self._process_message(message)

    async def _process_message(self, message: Any) -> None:
        """Process an incoming event message."""
        _LOGGER.debug(message)
        device_id = message.get("iddevice") if isinstance(message, dict) else None
        if device_id is None:
            _LOGGER.debug("Received message without iddevice field")
            return

        callbacks = self._item_callbacks.get(device_id, [])
        if not callbacks:
            _LOGGER.debug(f"No Callback for device id {device_id}")
            return

        for callback in callbacks[:]:
            try:
                await callback(device_id, message)
            except Exception as exc:
                _LOGGER.warning(f"Captured exception during callback: {str(exc)}")
