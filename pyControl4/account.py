"""Authenticates with the Control4 API, retrieves account and registered
controller info, and retrieves a bearer token for connecting to a Control4 Director.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, AsyncGenerator

import aiohttp
import asyncio
import base64
import binascii
import json
import logging

from .error_handling import check_response_for_error

AUTHENTICATION_ENDPOINT = "https://apis.control4.com/authentication/v1/rest"
CONTROLLER_AUTHORIZATION_ENDPOINT = (
    "https://apis.control4.com/authentication/v1/rest/authorization"
)
GET_CONTROLLERS_ENDPOINT = "https://apis.control4.com/account/v3/rest/accounts"
APPLICATION_KEY = "78f6791373d61bea49fdb9fb8897f1f3af193f11"

_LOGGER = logging.getLogger(__name__)


@asynccontextmanager
async def _null_async_context(
    session: aiohttp.ClientSession,
) -> AsyncGenerator[aiohttp.ClientSession, None]:
    """Yields a caller-provided session without closing it, so it can be used in
    the same `async with` as a temporary session that does need closing."""
    yield session


def _director_token_valid_seconds(token: str) -> int | None:
    """Returns how long a director JWT is valid for, in seconds, read from its
    ``iat`` and ``exp`` claims. Returns ``None`` if the token cannot be decoded
    as a JWT or either claim is missing, since the token is still usable even
    when its lifetime can't be read.

    The signature is not verified; only the (public) payload is read.
    """
    try:
        payload = token.split(".")[1]
        # Restore the base64 padding that JWTs strip.
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        # Control4 sends iat/exp as numbers, but int() also accepts a numeric
        # string, so this tolerates either.
        return int(claims["exp"]) - int(claims["iat"])
    except (IndexError, KeyError, ValueError, TypeError, binascii.Error):
        return None


class C4Account:
    def __init__(
        self,
        username: str,
        password: str,
        session: aiohttp.ClientSession | None = None,
    ):
        """Creates a Control4 account object.

        Parameters:
            `username` - Control4 account username/email.

            `password` - Control4 account password.

            `session` - (Optional) Allows the use of an `aiohttp.ClientSession`
                object for all network requests. This session will not be closed
                by the library. If not provided, the library will open and close
                its own `ClientSession`s as needed.
        """
        self.username = username
        self.password = password
        self.session = session

    @asynccontextmanager
    async def _get_session(self) -> AsyncGenerator[aiohttp.ClientSession, None]:
        """Returns the configured session or creates a temporary one.

        If self.session is set, yields it without closing.
        Otherwise, creates and closes a temporary session.
        """
        if self.session is not None:
            yield self.session
        else:
            async with aiohttp.ClientSession() as session:
                yield session

    async def _send_account_auth_request(self) -> str:
        """Used internally to retrieve an account bearer token. Returns the entire
        JSON response from the Control4 auth API.
        """
        data_dict = {
            "clientInfo": {
                "device": {
                    "deviceName": "pyControl4",
                    "deviceUUID": "0000000000000000",
                    "make": "pyControl4",
                    "model": "pyControl4",
                    "os": "Android",
                    "osVersion": "10",
                },
                "userInfo": {
                    "applicationKey": APPLICATION_KEY,
                    "password": self.password,
                    "userName": self.username,
                },
            }
        }
        async with self._get_session() as session:
            async with asyncio.timeout(10):
                async with session.post(
                    AUTHENTICATION_ENDPOINT, json=data_dict
                ) as resp:
                    text = await resp.text()
                    check_response_for_error(text)
                    return text

    async def _send_account_get_request(self, uri: str) -> str:
        """Used internally to send GET requests to the Control4 API,
        authenticated with the account bearer token. Returns the entire JSON
        response from the Control4 auth API.

        Parameters:
            `uri` - Full URI to send GET request to.
        """
        try:
            headers = {"Authorization": f"Bearer {self.account_bearer_token}"}
        except AttributeError:
            msg = (
                "The account bearer token is missing. "
                "Is your username/password correct?"
            )
            _LOGGER.error(msg)
            raise
        async with self._get_session() as session:
            async with asyncio.timeout(10):
                async with session.get(uri, headers=headers) as resp:
                    text = await resp.text()
                    check_response_for_error(text)
                    return text

    async def _send_controller_auth_request(self, controller_common_name: str) -> str:
        """Used internally to retrieve an director bearer token. Returns the
        entire JSON response from the Control4 auth API.

        Parameters:
            `controller_common_name`: Common name of the controller.
                See `get_account_controllers()` for details.
        """
        try:
            headers = {"Authorization": f"Bearer {self.account_bearer_token}"}
        except AttributeError:
            msg = (
                "The account bearer token is missing. "
                "Is your username/password correct?"
            )
            _LOGGER.error(msg)
            raise
        data_dict = {
            "serviceInfo": {
                "commonName": controller_common_name,
                "services": "director",
            }
        }
        async with self._get_session() as session:
            async with asyncio.timeout(10):
                async with session.post(
                    CONTROLLER_AUTHORIZATION_ENDPOINT,
                    headers=headers,
                    json=data_dict,
                ) as resp:
                    text = await resp.text()
                    check_response_for_error(text)
                    return text

    async def get_account_bearer_token(self) -> str:
        """Gets an account bearer token for making Control4 online API requests."""
        data = await self._send_account_auth_request()
        json_dict = json.loads(data)
        try:
            token: str = json_dict["authToken"]["token"]
            self.account_bearer_token = token
            return token
        except KeyError:
            msg = (
                "Did not receive an account bearer token. "
                "Is your username/password correct?"
            )
            _LOGGER.error(msg + data)
            raise

    async def get_account_controllers(self) -> dict[str, Any]:
        """Returns a dictionary of the information for all controllers registered
        to an account.

        Returns:
            ```
            {
                "controllerCommonName": "control4_MODEL_MACADDRESS",
                "href": "https://apis.control4.com/account/v3/rest/accounts/000000",
                "name": "Name"
            }
            ```
        """
        data = await self._send_account_get_request(GET_CONTROLLERS_ENDPOINT)
        json_dict = json.loads(data)
        try:
            result: dict[str, Any] = json_dict["account"]
            return result
        except KeyError:
            msg = "Did not receive account information from the Control4 API."
            _LOGGER.error(msg + " Response: " + data)
            raise

    async def get_controller_info(self, controller_href: str) -> dict[str, Any]:
        """Returns a dictionary of the information of a specific controller.

        Parameters:
            `controller_href` - The API `href` of the controller (get this from
                the output of `get_account_controllers()`)

        Returns:
            ```
            {
                'allowsPatching': True,
                'allowsSupport': False,
                'blockNotifications': False,
                'controllerCommonName': 'control4_MODEL_MACADDRESS',
                'controller': {
                    'href': 'https://apis.control4.com/account/v3/rest/accounts/000000/controller'  # noqa: E501
                },
                'created': '2017-08-26T18:33:31Z',
                'dealer': {
                    'href': 'https://apis.control4.com/account/v3/rest/dealers/12345'
                },
                'enabled': True,
                'hasLoggedIn': True,
                'href': 'https://apis.control4.com/account/v3/rest/accounts/000000',
                'id': 000000,
                'lastCheckIn': '2020-06-13T21:52:34Z',
                'licenses': {
                    'href': 'https://apis.control4.com/account/v3/rest/accounts/000000/licenses'  # noqa: E501
                },
                'modified': '2020-06-13T21:52:34Z',
                'name': 'Name',
                'provisionDate': '2017-08-26T18:35:11Z',
                'storage': {
                    'href': 'https://apis.control4.com/storage/v1/rest/accounts/000000'
                },
                'type': 'Consumer',
                'users': {
                    'href': 'https://apis.control4.com/account/v3/rest/accounts/000000/users'  # noqa: E501
                }
            }
            ```
        """
        data = await self._send_account_get_request(controller_href)
        json_dict: dict[str, Any] = json.loads(data)
        return json_dict

    async def get_controller_os_version(self, controller_href: str) -> str:
        """Returns the OS version of a controller as a string.

        Parameters:
            `controller_href` - The API `href` of the controller (get this from
                the output of `get_account_controllers()`)
        """
        data = await self._send_account_get_request(controller_href + "/controller")
        json_dict = json.loads(data)
        try:
            version: str = json_dict["osVersion"]
            return version
        except KeyError:
            msg = "Did not receive OS version from the Control4 API."
            _LOGGER.error(msg + " Response: " + data)
            raise

    async def get_director_bearer_token(
        self, controller_common_name: str
    ) -> dict[str, Any]:
        """Returns a dictionary with a director bearer token for making Control4
        Director API requests, and its time valid in seconds (usually 86400 seconds)

        Parameters:
            `controller_common_name`: Common name of the controller.
                See `get_account_controllers()` for details.
        """
        data = await self._send_controller_auth_request(controller_common_name)
        json_dict = json.loads(data)
        try:
            auth_token = json_dict.get("authToken", {})
            token = auth_token.get("token")
            valid_seconds = auth_token.get("validSeconds")
            if token is None or valid_seconds is None:
                raise KeyError("Missing token or validSeconds in authToken")
            return {"token": token, "validSeconds": valid_seconds}
        except KeyError:
            msg = "Did not receive a director bearer token from the Control4 API."
            _LOGGER.error(msg + " Response: " + data)
            raise

    async def _send_local_director_auth_request(
        self,
        ip: str,
        username: str,
        password: str,
        session_no_verify_ssl: aiohttp.ClientSession | None = None,
    ) -> str:
        """Used internally to request a director bearer token directly from a
        controller. Returns the controller's JSON response as a string.

        Parameters:
            `ip` - IP address of the Control4 Director/Controller.

            `username` - Local account username, e.g. `"pro-installer"`.

            `password` - That account's password.

            `session_no_verify_ssl` - (Optional) An `aiohttp.ClientSession` that
                does not verify SSL. If provided, it is not closed by the
                library.
        """
        data_dict = {"user": username, "password": password}
        url = f"https://{ip}/api/v1/localjwt"
        # Directors use self-signed certificates, so SSL verification must be
        # off. self.session is meant for the cloud API and may verify SSL, so it
        # is not reused here; a caller that wants to supply a session passes a
        # no-verify one explicitly.
        session_ctx: AbstractAsyncContextManager[aiohttp.ClientSession]
        if session_no_verify_ssl is not None:
            session_ctx = _null_async_context(session_no_verify_ssl)
        else:
            session_ctx = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=False)
            )
        async with session_ctx as session:
            async with asyncio.timeout(10):
                async with session.post(url, json=data_dict) as resp:
                    text = await resp.text()
                    check_response_for_error(text)
                    return text

    async def get_director_bearer_token_local(
        self,
        ip: str,
        username: str,
        password: str,
        session_no_verify_ssl: aiohttp.ClientSession | None = None,
    ) -> dict[str, Any]:
        """Returns a dictionary with a director bearer token obtained directly
        from the controller, and the number of seconds it is valid for (usually
        86400). Unlike `get_director_bearer_token`, this does not contact the
        Control4 cloud API (`apis.control4.com`), so it keeps working when the
        controller has no internet connection.

        This needs a **local** account on the controller. The Control4
        app/cloud account passed to `C4Account` is **not** a local account, and
        the controller rejects it with `BadCredentials` ("Incorrect password").

        `pro-installer` is the expected account: set its password in Composer
        Pro's Identity agent, whose purpose is to change the pro-installer
        login's password. On older OS versions, the default `root` /
        `t0talc0ntr0l4!` login can also work, but OS 3.1.1 removed that default
        password, so `pro-installer` is the portable choice.

        The returned token has the same form as one from
        `get_director_bearer_token`, for example:

            ```
            {
                "token": "eyJ...",
                "validSeconds": 86400
            }
            ```

        `validSeconds` is read from the token's own expiry claim, and is `None`
        if that claim can't be read.

        Parameters:
            `ip` - The IP address of the Control4 Director/Controller.

            `username` - Local account username, e.g. `"pro-installer"`.

            `password` - That account's password.

            `session_no_verify_ssl` - (Optional) An `aiohttp.ClientSession` that
                does not verify SSL, since the controller uses a self-signed
                certificate. If provided, it is not closed by the library. If
                omitted, a temporary no-verify session is opened and closed for
                this request.
        """
        data = await self._send_local_director_auth_request(
            ip, username, password, session_no_verify_ssl
        )
        json_dict = json.loads(data)
        token = json_dict.get("token") if isinstance(json_dict, dict) else None
        if not token:
            msg = "Did not receive a director bearer token from the controller."
            _LOGGER.error(msg + " Response: " + data)
            raise KeyError("Missing token in local director response")
        return {"token": token, "validSeconds": _director_token_valid_seconds(token)}
