"""PowerPay API client.

PowerPay replaced Firebase token auth with its own gateway (identity.powerpay.no):
sign-in is a Keycloak form (login.powerpay.no) that ends with a ``__Host-pp_session``
cookie on identity.powerpay.no, and all API calls are made with that cookie.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from typing import Any

import aiohttp

from .const import API_TIMEOUT, POWERPAY_API_BASE, POWERPAY_FASTIFY_BASE, POWERPAY_GATEWAY

_LOGGER = logging.getLogger(__name__)

_FORM_RE = re.compile(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"')


class PowerPayAuthError(Exception):
    """Raised when authentication fails."""


class PowerPayConnectionError(Exception):
    """Raised when connection to PowerPay fails."""


class PowerPayApiClient:
    """Client for the PowerPay API (cookie session via the PowerPay gateway)."""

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
        self._uid: str | None = None
        self._reported_session_shape = False

    @property
    def firebase_uid(self) -> str | None:
        """Return the PowerPay user ID (same value as the old Firebase uid)."""
        return self._uid

    async def _ensure_session(self) -> aiohttp.ClientSession:
        """Get or create an aiohttp session (needs its own cookie jar)."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                cookie_jar=aiohttp.CookieJar(),
                timeout=aiohttp.ClientTimeout(total=API_TIMEOUT),
            )
            self._owns_session = True
        return self._session

    async def async_authenticate(self) -> None:
        """Sign in through the gateway's Keycloak login form."""
        session = await self._ensure_session()
        session.cookie_jar.clear()
        try:
            async with session.get(
                f"{POWERPAY_GATEWAY}/auth/login", params={"return_to": "/home"}
            ) as resp:
                page = await resp.text()
            match = _FORM_RE.search(page)
            if not match:
                _LOGGER.error(
                    "PowerPay login form not found (status=%s, length=%d)",
                    resp.status,
                    len(page),
                )
                raise PowerPayConnectionError("PowerPay login form not found")
            action = html.unescape(match.group(1))

            async with session.post(
                action,
                data={"username": self._email, "password": self._password, "credentialId": ""},
            ) as resp:
                body = await resp.text()
                _LOGGER.debug("PowerPay login submit ended with HTTP %s", resp.status)
                if "kc-form-login" in body or "login-actions/authenticate" in str(resp.url):
                    raise PowerPayAuthError(
                        "PowerPay sign-in failed (wrong email/password or extra step required)"
                    )

            async with session.get(f"{POWERPAY_GATEWAY}/auth/session") as resp:
                data = await resp.json(content_type=None)
        except aiohttp.ClientError as err:
            _LOGGER.error("PowerPay sign-in connection error: %s", type(err).__name__)
            raise PowerPayConnectionError("Cannot connect to PowerPay") from None
        except (ValueError, TypeError) as err:
            _LOGGER.error("PowerPay sign-in returned unexpected data: %s", type(err).__name__)
            raise PowerPayConnectionError("Unexpected PowerPay response") from None

        if not isinstance(data, dict) or not data.get("authenticated"):
            _LOGGER.error("PowerPay sign-in produced no session")
            raise PowerPayAuthError("PowerPay sign-in did not create a session")
        self._uid = (data.get("user") or {}).get("pp_uid")
        _LOGGER.debug("PowerPay sign-in successful")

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
        """Call a PowerPay REST API endpoint with the session cookie.

        ``other_options`` is accepted for call-site compatibility only.
        """
        session = await self._ensure_session()
        if self._uid is None:
            await self.async_authenticate()

        base = POWERPAY_FASTIFY_BASE if api_name == "fastify" else POWERPAY_API_BASE
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if method.upper() in ("DELETE", "PATCH", "POST", "PUT"):
            headers["X-PowerPay-Request"] = "browser"
            # The gateway rejects state-changing calls without a browser-like origin.
            headers["Origin"] = "https://app.powerpay.no"
            headers["Referer"] = "https://app.powerpay.no/"

        url = f"{base}{api_namespace_path}"
        if endpoint:
            url += f"/{endpoint}"
        params = {k: str(v) for k, v in (query_params or {}).items() if v is not None}

        try:
            async with session.request(
                method, url, headers=headers, params=params, json=body
            ) as resp:
                if resp.status in (401, 403) and _retry:
                    _LOGGER.warning("API returned %d, signing in again", resp.status)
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
                    _LOGGER.error(
                        "API call failed: status=%d",
                        resp.status,
                    )
                    raise PowerPayConnectionError(f"API call failed with status {resp.status}")
                if not response_text:
                    return None
                try:
                    data = json.loads(response_text)
                except (json.JSONDecodeError, ValueError) as err:
                    raise PowerPayConnectionError(f"Could not parse API response: {err}") from err
                return self._unwrap(data)
        except aiohttp.ClientError:
            raise PowerPayConnectionError("PowerPay API request failed") from None

    @staticmethod
    def _unwrap(data: Any) -> Any:
        """Unwrap the fastify ag-Grid envelope; pass python responses through."""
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

        if not self._reported_session_shape:
            self._reported_session_shape = True
            data = result.get("data") if isinstance(result, dict) else None
            rows = data if isinstance(data, list) else result
            first = rows[0] if isinstance(rows, list) and rows else rows
            fields = (
                "session_id",
                "device_id",
                "device_details",
                "outlet_index",
                "outlet_id",
                "archived",
                "status",
                "power",
                "start_energy",
                "end_energy",
                "duration",
                "price_set",
                "price_basis",
            )
            _LOGGER.warning(
                "PowerPay session response: root=%s data=%s size=%s row_fields=%s",
                type(result).__name__,
                type(data).__name__,
                len(rows) if isinstance(rows, list) else None,
                {key: type(first[key]).__name__ for key in fields if key in first}
                if isinstance(first, dict)
                else {},
            )

        if isinstance(result, dict) and "session_id" not in result:
            result = result.get("data", result)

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

        if isinstance(result, dict) and "data" in result and result.get("success") is not False:
            result = result["data"]
        if isinstance(result, list):
            return [s for s in result if isinstance(s, dict)]
        raise PowerPayConnectionError("Unexpected PowerPay session history response")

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
                            "filter": self._uid,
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
