"""Tests for the local (cloud-free) director token flow on C4Account —
`get_director_bearer_token_local` and the `_director_token_valid_seconds`
helper. See issue #77.
"""

import base64
import json
from unittest.mock import AsyncMock, patch

import pytest

from pyControl4.account import C4Account, _director_token_valid_seconds
from pyControl4.error_handling import BadCredentials, Unauthorized


def make_jwt(claims: dict) -> str:
    """Builds a JWT-shaped string with the given payload claims. The header and
    signature are placeholders, since only the payload is read."""

    def segment(data: dict) -> str:
        raw = base64.urlsafe_b64encode(json.dumps(data).encode())
        return raw.rstrip(b"=").decode()

    return f"{segment({'alg': 'none'})}.{segment(claims)}.signature"


@pytest.fixture
def account():
    return C4Account("cloud-user@example.com", "cloud-password")


@pytest.mark.asyncio
async def test_local_token_returns_token_and_valid_seconds(account):
    """A valid response yields the token and the lifetime from its exp/iat."""
    token = make_jwt(
        {"Permissions": "/sysman,/director", "iat": 1000, "exp": 1000 + 86400}
    )
    response = json.dumps({"token": token})
    with patch.object(
        account,
        "_send_local_director_auth_request",
        new=AsyncMock(return_value=response),
    ):
        result = await account.get_director_bearer_token_local(
            "192.168.1.25", "pro-installer", "secret"
        )
    assert result == {"token": token, "validSeconds": 86400}


@pytest.mark.asyncio
async def test_local_token_passes_username_and_password(account):
    """The local account username and password are what get sent, not the
    cloud account the C4Account was created with."""
    token = make_jwt({"iat": 0, "exp": 1})
    sender = AsyncMock(return_value=json.dumps({"token": token}))
    with patch.object(account, "_send_local_director_auth_request", new=sender):
        await account.get_director_bearer_token_local(
            "10.0.0.5", "pro-installer", "local-password"
        )
    sender.assert_awaited_once()
    args = sender.await_args.args
    assert args[0] == "10.0.0.5"
    assert args[1] == "pro-installer"
    assert args[2] == "local-password"


@pytest.mark.asyncio
async def test_local_token_missing_token_raises(account):
    """A response without a token raises rather than returning None."""
    response = json.dumps({"error": "something unexpected"})
    with patch.object(
        account,
        "_send_local_director_auth_request",
        new=AsyncMock(return_value=response),
    ):
        with pytest.raises(KeyError):
            await account.get_director_bearer_token_local(
                "192.168.1.25", "pro-installer", "secret"
            )


@pytest.mark.asyncio
async def test_local_token_undecodable_token_has_none_valid_seconds(account):
    """A token whose claims can't be read still comes back, with
    validSeconds None rather than a guessed number."""
    response = json.dumps({"token": "not-a-jwt"})
    with patch.object(
        account,
        "_send_local_director_auth_request",
        new=AsyncMock(return_value=response),
    ):
        result = await account.get_director_bearer_token_local(
            "192.168.1.25", "pro-installer", "secret"
        )
    assert result["token"] == "not-a-jwt"
    assert result["validSeconds"] is None


def test_incorrect_password_raises_bad_credentials():
    """The director's wrong-password response maps to BadCredentials, a
    subclass of Unauthorized. Observed response from a real controller."""
    from pyControl4.error_handling import check_response_for_error

    response = json.dumps({"error": "Unauthorized", "details": "Incorrect password"})
    with pytest.raises(BadCredentials):
        check_response_for_error(response)
    with pytest.raises(Unauthorized):
        check_response_for_error(response)


def test_valid_seconds_numeric_claims():
    assert (
        _director_token_valid_seconds(make_jwt({"iat": 100, "exp": 100 + 3600})) == 3600
    )


def test_valid_seconds_string_claims():
    """Control4 sends numbers, but a numeric string is tolerated too."""
    token = make_jwt({"iat": "1000", "exp": "87400"})
    assert _director_token_valid_seconds(token) == 86400


def test_valid_seconds_missing_claim_is_none():
    assert _director_token_valid_seconds(make_jwt({"iat": 100})) is None


def test_valid_seconds_not_a_jwt_is_none():
    assert _director_token_valid_seconds("garbage") is None
    assert _director_token_valid_seconds("") is None
