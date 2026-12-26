"""Tests for the PowerPay API client."""

from __future__ import annotations

import re

import pytest
from aioresponses import aioresponses

from custom_components.powerpay.api import (
    PowerPayApiClient,
    PowerPayAuthError,
    PowerPayConnectionError,
)
from custom_components.powerpay.const import (
    POWERPAY_API_BASE,
    POWERPAY_FASTIFY_BASE,
    POWERPAY_GATEWAY,
)

from .conftest import (
    MOCK_EMAIL,
    MOCK_GATEWAY_SESSION,
    MOCK_LOGIN_PAGE,
    MOCK_LOGIN_PAGE_ERROR,
    MOCK_PASSWORD,
    MOCK_RAW_SESSION,
    MOCK_SESSION_ID,
    MOCK_UID,
)

KEYCLOAK_AUTH_URL = (
    "https://login.powerpay.no/realms/powerpay/protocol/openid-connect/auth?client_id=gateway"
)
LOGIN_ACTION_URL = re.compile(r"https://login\.powerpay\.no/realms/powerpay/login-actions/.*")
GATEWAY_LOGIN_URL = re.compile(re.escape(f"{POWERPAY_GATEWAY}/auth/login") + r"(\?.*)?$")
GATEWAY_SESSION_URL = f"{POWERPAY_GATEWAY}/auth/session"
GATEWAY_CALLBACK_URL = f"{POWERPAY_GATEWAY}/auth/callback?code=abc"
APP_HOME_URL = "https://app.powerpay.no/home"


def _endpoint(path: str) -> re.Pattern:
    """Path-anchored matcher that tolerates a trailing query string.

    aioresponses matches the exact registered URL (query included), so a bare
    URL won't match a request carrying ?expand=... — register a regex instead.
    """
    return re.compile(re.escape(path) + r"(\?.*)?$")


# REST endpoints matched by path, ignoring any query string.
SESSION_URL = _endpoint(f"{POWERPAY_API_BASE}/enduser/session")
SESSION_HISTORY_URL = _endpoint(f"{POWERPAY_API_BASE}/enduser/session/history")
SESSION_END_URL = _endpoint(f"{POWERPAY_API_BASE}/enduser/session/end")
SITES_URL = _endpoint(f"{POWERPAY_API_BASE}/enduser/sites")
PURCHASES_URL = _endpoint(f"{POWERPAY_API_BASE}/enduser/purchases")
USER_PRIVILEGES_URL = _endpoint(f"{POWERPAY_FASTIFY_BASE}/user-privileges/list")


@pytest.fixture
def api_client():
    """Create an API client for testing."""
    return PowerPayApiClient(email=MOCK_EMAIL, password=MOCK_PASSWORD)


@pytest.fixture
def authed_client():
    """A client that is already signed in, so no login is triggered."""
    client = PowerPayApiClient(email=MOCK_EMAIL, password=MOCK_PASSWORD)
    client._user_id = MOCK_UID
    return client


def _mock_login(m: aioresponses, login_result: str = "ok", session=None) -> None:
    """Register the gateway -> Keycloak -> gateway login round trip."""
    m.get(GATEWAY_LOGIN_URL, status=302, headers={"Location": KEYCLOAK_AUTH_URL})
    m.get(KEYCLOAK_AUTH_URL, status=200, body=MOCK_LOGIN_PAGE)
    if login_result == "ok":
        m.post(LOGIN_ACTION_URL, status=302, headers={"Location": GATEWAY_CALLBACK_URL})
        m.get(GATEWAY_CALLBACK_URL, status=302, headers={"Location": APP_HOME_URL})
        m.get(APP_HOME_URL, status=200, body="<html></html>")
        m.get(GATEWAY_SESSION_URL, payload=session or MOCK_GATEWAY_SESSION)
    else:
        m.post(LOGIN_ACTION_URL, status=200, body=MOCK_LOGIN_PAGE_ERROR)


# aiohttp creates a cleanup thread on session close that the HA test framework
# flags as a lingering thread. This is harmless. Override the verify_cleanup
# fixture for this module to allow it.
@pytest.fixture(autouse=True)
def _skip_thread_check(monkeypatch):
    """Disable the HA thread check for API tests (aiohttp cleanup threads)."""
    import threading

    original_enumerate = threading.enumerate
    monkeypatch.setattr(
        threading,
        "enumerate",
        lambda: [
            t
            for t in original_enumerate()
            if not t.name.startswith("Thread-") or "_run_safe_shutdown_loop" not in t.name
        ],
    )


class TestKeycloakAuth:
    """Tests for the Keycloak sign-in through the identity gateway."""

    @pytest.mark.asyncio
    async def test_sign_in_success(self, api_client: PowerPayApiClient):
        with aioresponses() as m:
            _mock_login(m)
            await api_client.async_authenticate()
            assert api_client.user_id == MOCK_UID
            # The credentials went to the Keycloak form action.
            post_calls = [c for (meth, _u), c in m.requests.items() if meth == "POST"]
            data = post_calls[0][0].kwargs["data"]
            assert data["username"] == MOCK_EMAIL
            assert data["password"] == MOCK_PASSWORD
            await api_client.async_close()

    @pytest.mark.asyncio
    async def test_sign_in_invalid_credentials(self, api_client: PowerPayApiClient):
        with aioresponses() as m:
            _mock_login(m, login_result="bad")
            with pytest.raises(PowerPayAuthError, match="Ugyldig brukernavn eller passord"):
                await api_client.async_authenticate()
            assert api_client.user_id is None
            await api_client.async_close()

    @pytest.mark.asyncio
    async def test_keycloak_still_logged_in_skips_form(self, api_client: PowerPayApiClient):
        """With a live Keycloak login the redirects go straight back to the app."""
        with aioresponses() as m:
            m.get(GATEWAY_LOGIN_URL, status=302, headers={"Location": KEYCLOAK_AUTH_URL})
            m.get(KEYCLOAK_AUTH_URL, status=302, headers={"Location": GATEWAY_CALLBACK_URL})
            m.get(GATEWAY_CALLBACK_URL, status=302, headers={"Location": APP_HOME_URL})
            m.get(APP_HOME_URL, status=200, body="<html></html>")
            m.get(GATEWAY_SESSION_URL, payload=MOCK_GATEWAY_SESSION)
            await api_client.async_authenticate()
            assert api_client.user_id == MOCK_UID
            assert not [k for k in m.requests if k[0] == "POST"]
            await api_client.async_close()

    @pytest.mark.asyncio
    async def test_gateway_session_not_authenticated(self, api_client: PowerPayApiClient):
        with aioresponses() as m:
            _mock_login(m, session={"authenticated": False})
            with pytest.raises(PowerPayAuthError, match="no signed-in session"):
                await api_client.async_authenticate()
            await api_client.async_close()

    @pytest.mark.asyncio
    async def test_login_form_missing(self, api_client: PowerPayApiClient):
        with aioresponses() as m:
            m.get(GATEWAY_LOGIN_URL, status=302, headers={"Location": KEYCLOAK_AUTH_URL})
            m.get(KEYCLOAK_AUTH_URL, status=200, body="<html>maintenance</html>")
            with pytest.raises(PowerPayConnectionError, match="login form not found"):
                await api_client.async_authenticate()
            await api_client.async_close()

    def test_login_form_action_unescaped(self):
        action = PowerPayApiClient._login_form_action(MOCK_LOGIN_PAGE)
        assert action is not None
        assert "&amp;" not in action
        assert "execution=def&client_id=gateway" in action


class TestUnwrap:
    """Tests for the response unwrap helper."""

    def test_python_list_passthrough(self):
        data = [{"session_id": "1"}, {"session_id": "2"}]
        assert PowerPayApiClient._unwrap(data) == data

    def test_python_dict_passthrough(self):
        data = {"session_id": "abc", "energy": 100}
        assert PowerPayApiClient._unwrap(data) == data

    def test_fastify_ag_grid_unwrap(self):
        data = {
            "success": True,
            "rowIdKey": "id",
            "data": {"rowData": [{"id": 1}], "rowCount": 1},
        }
        assert PowerPayApiClient._unwrap(data) == [{"id": 1}]

    def test_fastify_empty_ag_grid(self):
        data = {"success": True, "data": {"rowData": [], "rowCount": 0}}
        assert PowerPayApiClient._unwrap(data) == []


class TestRestTransport:
    """Tests for the REST transport (async_server_action)."""

    @pytest.mark.asyncio
    async def test_python_get_returns_bare_json(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            m.get(SESSION_URL, payload=[{"id": 1}])
            result = await authed_client.async_server_action(
                api_name="python", endpoint="session", method="GET"
            )
            assert result == [{"id": 1}]

    @pytest.mark.asyncio
    async def test_get_has_no_auth_or_csrf_header(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            m.get(SESSION_URL, payload=[])
            await authed_client.async_server_action(
                api_name="python", endpoint="session", method="GET"
            )
            # aioresponses records the request; pull the headers it saw.
            (_req_key, calls) = next(iter(m.requests.items()))
            headers = calls[0].kwargs["headers"]
        assert "token" not in headers
        assert "Authorization" not in headers
        assert "X-PowerPay-Request" not in headers
        assert "Origin" not in headers

    @pytest.mark.asyncio
    async def test_fastify_via_gateway_and_unwraps(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            m.post(
                USER_PRIVILEGES_URL,
                payload={"success": True, "data": {"rowData": [{"id": 1}], "rowCount": 1}},
            )
            result = await authed_client.async_server_action(
                api_name="fastify",
                endpoint="list",
                method="POST",
                api_namespace_path="/user-privileges",
                body={"agGridRequest": {}},
            )
            assert result == [{"id": 1}]
            (_req_key, calls) = next(iter(m.requests.items()))
            headers = calls[0].kwargs["headers"]
        assert headers["X-PowerPay-Request"] == "browser"
        assert headers["Origin"] == "https://app.powerpay.no"
        assert "Authorization" not in headers

    @pytest.mark.asyncio
    async def test_non_200_raises(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            m.get(SESSION_URL, status=500, body="boom")
            with pytest.raises(PowerPayConnectionError):
                await authed_client.async_server_action(
                    api_name="python", endpoint="session", method="GET"
                )

    @pytest.mark.asyncio
    async def test_401_triggers_reauth_and_retry(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            # First call rejected, sign in again, retry succeeds.
            m.get(SESSION_URL, status=401)
            _mock_login(m)
            m.get(SESSION_URL, payload=[{"id": 1}])
            result = await authed_client.async_server_action(
                api_name="python", endpoint="session", method="GET"
            )
            assert result == [{"id": 1}]


class TestHighLevelMethods:
    """Tests for the high-level API methods over the REST transport."""

    @pytest.mark.asyncio
    async def test_get_active_sessions(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            m.get(SESSION_URL, payload=[MOCK_RAW_SESSION])
            result = await authed_client.async_get_active_sessions()
            assert len(result) == 1
            assert result[0]["session_id"] == MOCK_SESSION_ID

    @pytest.mark.asyncio
    async def test_get_active_sessions_empty(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            m.get(SESSION_URL, payload=[])
            result = await authed_client.async_get_active_sessions()
            assert result == []

    @pytest.mark.asyncio
    async def test_get_sites(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            m.get(SITES_URL, payload=[{"site_id": "a"}, {"site_id": "b"}])
            result = await authed_client.async_get_sites()
            assert len(result) == 2

    @pytest.mark.asyncio
    async def test_get_session_history(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            m.get(SESSION_HISTORY_URL, payload=[MOCK_RAW_SESSION])
            result = await authed_client.async_get_session_history(limit=100)
            assert len(result) == 1
            assert result[0]["session_id"] == MOCK_SESSION_ID

    @pytest.mark.asyncio
    async def test_end_session(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            m.put(SESSION_END_URL, payload={"success": True})
            result = await authed_client.async_end_session(MOCK_SESSION_ID)
            assert result == {"success": True}
            (_req_key, calls) = next(iter(m.requests.items()))
            headers = calls[0].kwargs["headers"]
            assert headers["X-PowerPay-Request"] == "browser"
            assert headers["Origin"] == "https://app.powerpay.no"

    @pytest.mark.asyncio
    async def test_purchases_via_server_action(self, authed_client: PowerPayApiClient):
        with aioresponses() as m:
            m.get(PURCHASES_URL, payload=[{"currency": "NOK"}])
            result = await authed_client.async_server_action(
                api_name="python",
                endpoint="purchases",
                method="GET",
                query_params={"limit": "20"},
            )
            assert result == [{"currency": "NOK"}]


class TestFullAuth:
    """Tests for the authentication flow."""

    @pytest.mark.asyncio
    async def test_first_call_signs_in(self, api_client: PowerPayApiClient):
        with aioresponses() as m:
            _mock_login(m)
            m.get(SESSION_URL, payload=[])
            result = await api_client.async_get_active_sessions()
            assert result == []
            assert api_client.user_id == MOCK_UID
            await api_client.async_close()

    def test_owns_session_default(self):
        """Client without a provided session should own its created session."""
        client = PowerPayApiClient(email=MOCK_EMAIL, password=MOCK_PASSWORD)
        assert client._owns_session is True

    def test_does_not_own_provided_session(self):
        """Client with a provided session should not own it."""
        from unittest.mock import MagicMock

        mock_session = MagicMock()
        client = PowerPayApiClient(email=MOCK_EMAIL, password=MOCK_PASSWORD, session=mock_session)
        assert client._owns_session is False
