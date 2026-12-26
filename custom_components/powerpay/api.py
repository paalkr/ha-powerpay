"""PowerPay API client.

Handles Keycloak sign-in through PowerPay's identity gateway and data fetching
through the REST APIs the gateway proxies.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from typing import Any

import aiohttp

from .const import (
    API_TIMEOUT,
    POWERPAY_API_BASE,
    POWERPAY_APP_ORIGIN,
    POWERPAY_FASTIFY_BASE,
    POWERPAY_GATEWAY,
    POWERPAY_LOGIN_HOST,
)

_LOGGER = logging.getLogger(__name__)

# The Keycloak login form and its error message on the login page.
_LOGIN_FORM_ACTION = re.compile(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', re.S)
_LOGIN_FORM_ACTION_ALT = re.compile(r'<form[^>]*action="([^"]+)"[^>]*id="kc-form-login"', re.S)
_LOGIN_ERROR = re.compile(r'id="input-error[^"]*"[^>]*>\s*([^<]+?)\s*<', re.S)

# The gateway wants this header and the app's Origin on state-changing
# requests (CSRF guard); without them it answers 403 invalid_request.
_MUTATING_METHODS = {"DELETE", "PATCH", "POST", "PUT"}


class PowerPayAuthError(Exception):
    """Raised when authentication fails."""


class PowerPayConnectionError(Exception):
    """Raised when connection to PowerPay fails."""


class PowerPayApiClient:
    """Client for the PowerPay API.

    PowerPay has no documented public API. The web app signs in with Keycloak
    through the identity gateway at identity.powerpay.no and then calls the
    REST APIs through the same gateway, authenticated by the gateway's session
    cookie. This client does the same:
    1. Opens the gateway's login, posts email/password to the Keycloak login
       form and follows the redirects back, which leaves the session cookie in
       the cookie jar
    2. Reads the user ID from the gateway's /auth/session
    3. Calls the python API ({gateway}/api/v1) and the fastify report API
       ({gateway}/report) with that cookie
    """

    def __init__(
        self,
        email: str,
        password: str,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        """Initialize the API client."""
        self._email = email
        self._password = password
        self._session = session
        self._owns_session = session is None
        self._user_id: str | None = None

    @property
    def user_id(self) -> str | None:
        """Return the PowerPay user ID (pp_uid from the gateway session)."""
        return self._user_id

    async def _ensure_session(self) -> aiohttp.ClientSession:
        """Get or create an aiohttp session."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(),
                timeout=aiohttp.ClientTimeout(total=API_TIMEOUT),
            )
            self._owns_session = True
        return self._session

    async def async_authenticate(self) -> None:
        """Sign in through the identity gateway and Keycloak.

        Raises PowerPayAuthError when Keycloak does not accept the credentials
        or asks for something this client can't do (a required action, MFA).
        """
        session = await self._ensure_session()
        self._user_id = None
        try:
            # Gateway -> 302 to Keycloak's login page (sets the gateway's
            # transaction cookie and Keycloak's auth-session cookies). If the
            # Keycloak login is still valid, Keycloak skips the form and the
            # redirects end back at the app with a new gateway session.
            async with session.get(
                f"{POWERPAY_GATEWAY}/auth/login", params={"return_to": "/home"}
            ) as resp:
                page = await resp.text()
                if resp.status != 200:
                    raise PowerPayConnectionError(f"Login page not reached: status={resp.status}")
                if resp.url.host != POWERPAY_LOGIN_HOST:
                    _LOGGER.debug(
                        "Keycloak login still valid, no form (landed on %s)", resp.url.host
                    )
                    await self._async_load_gateway_session()
                    return

            action = self._login_form_action(page)
            if action is None:
                raise PowerPayConnectionError("Keycloak login form not found on the login page")

            # Keycloak -> 302 to the gateway callback -> gateway sets its session
            # cookie and redirects to the app. A wrong password lands back on
            # the Keycloak login page with an error.
            async with session.post(
                action,
                data={"username": self._email, "password": self._password, "credentialId": ""},
            ) as resp:
                page = await resp.text()
                if resp.url.host == POWERPAY_LOGIN_HOST:
                    match = _LOGIN_ERROR.search(page)
                    reason = html.unescape(match.group(1)) if match else "login not completed"
                    _LOGGER.error("PowerPay sign-in failed: %s", reason)
                    raise PowerPayAuthError(f"Sign-in failed: {reason}")
        except aiohttp.ClientError as err:
            raise PowerPayConnectionError(f"Cannot reach PowerPay sign-in: {err}") from err

        await self._async_load_gateway_session()
        _LOGGER.debug("PowerPay sign-in successful for user_id=%s", self._user_id)

    @staticmethod
    def _login_form_action(page: str) -> str | None:
        """Return the Keycloak login form's action URL, or None."""
        match = _LOGIN_FORM_ACTION.search(page) or _LOGIN_FORM_ACTION_ALT.search(page)
        return html.unescape(match.group(1)) if match else None

    async def _async_load_gateway_session(self) -> None:
        """Read the signed-in user from the gateway session."""
        session = await self._ensure_session()
        try:
            async with session.get(
                f"{POWERPAY_GATEWAY}/auth/session", headers={"Accept": "application/json"}
            ) as resp:
                if resp.status != 200:
                    raise PowerPayAuthError(f"Gateway session check failed: status={resp.status}")
                data = await resp.json(content_type=None)
        except aiohttp.ClientError as err:
            raise PowerPayConnectionError(f"Cannot reach PowerPay gateway: {err}") from err

        if not isinstance(data, dict) or not data.get("authenticated"):
            raise PowerPayAuthError("Gateway reports no signed-in session after login")
        user = data.get("user") or {}
        user_id = user.get("pp_uid") if isinstance(user, dict) else None
        if not user_id:
            raise PowerPayAuthError("Gateway session has no user ID")
        self._user_id = user_id

    async def _async_ensure_authenticated(self) -> None:
        """Sign in if there is no gateway session yet.

        The session cookie's lifetime is set by the gateway; an expired one
        shows up as a 401 and is handled by re-authenticating once.
        """
        if not self._user_id:
            await self.async_authenticate()

    async def async_server_action(
        self,
        api_name: str,
        endpoint: str,
        method: str = "GET",
        body: dict | None = None,
        api_namespace_path: str = "/enduser",
        query_params: dict[str, str] | None = None,
        other_options: dict | None = None,
        _retry: bool = True,
    ) -> Any:
        """Call a PowerPay REST API endpoint through the identity gateway.

        PowerPay's web app talks to two backends, both proxied by the gateway
        and authenticated by its session cookie:
        - the "python" API at {gateway}/api/v1
        - the "fastify" report API at {gateway}/report

        The request URL is ``{base}{api_namespace_path}/{endpoint}`` plus query
        params. ``other_options`` is accepted for call-site compatibility but no
        longer maps to anything (it configured the old server-action proxy).
        """
        await self._async_ensure_authenticated()
        session = await self._ensure_session()

        base = POWERPAY_FASTIFY_BASE if api_name == "fastify" else POWERPAY_API_BASE
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if method.upper() in _MUTATING_METHODS:
            headers["X-PowerPay-Request"] = "browser"
            headers["Origin"] = POWERPAY_APP_ORIGIN

        url = f"{base}{api_namespace_path}"
        if endpoint:
            url += f"/{endpoint}"

        params = {k: str(v) for k, v in (query_params or {}).items() if v is not None}

        try:
            async with session.request(
                method,
                url,
                headers=headers,
                params=params,
                json=body if body is not None else None,
            ) as resp:
                if resp.status in (401, 403) and _retry:
                    _LOGGER.warning("API returned %d, re-authenticating", resp.status)
                    await self.async_authenticate()
                    return await self.async_server_action(
                        api_name,
                        endpoint,
                        method,
                        body,
                        api_namespace_path,
                        query_params,
                        other_options,
                        _retry=False,
                    )

                response_text = await resp.text()

                if resp.status != 200:
                    # The response body can hold personal data: debug level only.
                    path = f"{api_name} {api_namespace_path}/{endpoint.split('?', 1)[0]}"
                    _LOGGER.error("API call failed: %s %s, status=%d", method, path, resp.status)
                    _LOGGER.debug("API error response for %s: %s", path, response_text[:500])
                    raise PowerPayConnectionError(f"API call failed with status {resp.status}")

                if not response_text:
                    return None

                try:
                    data = json.loads(response_text)
                except (json.JSONDecodeError, ValueError) as err:
                    raise PowerPayConnectionError(f"Could not parse API response: {err}") from err

                return self._unwrap(data)

        except aiohttp.ClientError as err:
            raise PowerPayConnectionError(f"API request failed: {err}") from err

    @staticmethod
    def _unwrap(data: Any) -> Any:
        """Unwrap the fastify ag-Grid envelope; pass python responses through.

        The python API (api/v1) returns bare JSON (list or dict). The fastify
        report API wraps ag-Grid results as
        ``{"success": ..., "rowIdKey": ..., "data": {"rowData": [...], "rowCount": N}}``.
        """
        if isinstance(data, dict):
            inner = data.get("data")
            if isinstance(inner, dict) and "rowData" in inner:
                return inner.get("rowData", [])
        return data

    # ---- High-level API methods ----

    async def async_get_active_sessions(self) -> list[dict]:
        """Get current (non-archived) sessions for the user.

        The /enduser/session endpoint returns only current sessions.
        A session is considered active if it's not archived, regardless
        of end_ts (which is a scheduled end time, not the actual end).
        """
        result = await self.async_server_action(
            api_name="python",
            endpoint="session",
            method="GET",
            api_namespace_path="/enduser",
            query_params={"expand": "photo"},
            other_options={"cache": "no-store"},
        )

        if result is None:
            return []

        if isinstance(result, list):
            return [s for s in result if isinstance(s, dict)]
        if isinstance(result, dict) and "session_id" in result:
            return [result]
        return []

    async def async_get_session_detail(self, session_id: str) -> dict | None:
        """Get detailed session info including consumption data."""
        result = await self.async_server_action(
            api_name="python",
            endpoint="session",
            method="GET",
            api_namespace_path="/enduser",
            query_params={
                "session_id": session_id,
                "include_details": "true",
            },
        )

        if isinstance(result, dict):
            return result
        if isinstance(result, list) and result:
            return result[0]
        return None

    async def async_get_session_consumption(self, session_id: str) -> list[dict]:
        """Get hourly consumption data for a session."""
        result = await self.async_server_action(
            api_name="python",
            endpoint="session/consumption",
            method="GET",
            api_namespace_path="/enduser",
            query_params={"session_id": session_id},
        )

        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "data" in result:
            return result["data"]
        return []

    async def async_get_sites(self) -> list[dict]:
        """Get all available sites."""
        result = await self.async_server_action(
            api_name="python",
            endpoint="sites",
            method="GET",
            api_namespace_path="/enduser",
            other_options={
                "fetchCacheRevalidationTime": 300,
                "isPublicEndpoint": True,
            },
        )

        if isinstance(result, list):
            return result
        if isinstance(result, dict) and "data" in result:
            return result["data"]
        return []

    async def async_get_session_history(self, limit: int = 100) -> list[dict]:
        """Get session history (completed sessions)."""
        result = await self.async_server_action(
            api_name="python",
            endpoint="session/history",
            method="GET",
            api_namespace_path="/enduser",
            query_params={"limit": str(limit)},
            other_options={"cache": "no-store"},
        )

        if isinstance(result, list):
            return [s for s in result if isinstance(s, dict)]
        return []

    async def async_get_user_privileges(self) -> dict | None:
        """Get user privileges from the fastify backend."""
        result = await self.async_server_action(
            api_name="fastify",
            endpoint="list",
            method="POST",
            body={
                "agGridRequest": {
                    "startRow": 0,
                    "endRow": 1000,
                    "rowGroupCols": [],
                    "valueCols": [],
                    "pivotCols": [],
                    "pivotMode": False,
                    "groupKeys": [],
                    "filterModel": {
                        "userPrivilege.userId": {
                            "filterType": "text",
                            "type": "equals",
                            "filter": self._user_id,
                        }
                    },
                    "sortModel": [],
                }
            },
            api_namespace_path="/user-privileges",
        )

        return result

    async def async_start_session(
        self,
        device_id: str,
        outlet_index: int,
        cost_limit: int = 1000000000,
        energy_limit: int = 100000000,
        session_end: int | None = None,
    ) -> str | None:
        """Start a new session on a device outlet.

        Args:
            device_id: The device UUID.
            outlet_index: The outlet number (1-4).
            cost_limit: Max cost in øre (default ~unlimited).
            energy_limit: Max energy in Wh (default ~unlimited).
            session_end: End timestamp in ms (default 10 years from now).

        Returns:
            The new session ID if successful, None otherwise.
        """
        if session_end is None:
            session_end = int((time.time() + 10 * 365.25 * 24 * 3600) * 1000)

        result = await self.async_server_action(
            api_name="python",
            endpoint="session",
            method="POST",
            body={
                "device_id": device_id,
                "outlet_index": outlet_index,
                "session_end": session_end,
                "energy_limit": energy_limit,
                "cost_limit": cost_limit,
            },
            api_namespace_path="/enduser",
        )

        if isinstance(result, dict):
            session_id = result.get("session_id")
            if session_id:
                _LOGGER.info("Started session: %s", session_id)
                return session_id

        _LOGGER.warning("Session start did not return a session ID")
        return None

    async def async_end_session(self, session_id: str) -> dict | None:
        """End an active session (turns off the outlet)."""
        result = await self.async_server_action(
            api_name="python",
            endpoint=f"session/end?session_id={session_id}",
            method="PUT",
            api_namespace_path="/enduser",
        )
        return result

    async def async_close(self) -> None:
        """Close the API client session."""
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()
