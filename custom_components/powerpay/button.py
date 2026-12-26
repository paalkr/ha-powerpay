"""Button platform for PowerPay: export the account history."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .api import PowerPayAuthError, PowerPayConnectionError
from .const import DOMAIN
from .entity import PowerPayAccountEntity
from .history_export import async_fetch_history, write_history_archive

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import PowerPayCoordinator

_LOGGER = logging.getLogger(__name__)

EXPORT_DIR = "powerpay_exports"
EXPORT_TIMEOUT = 180


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the PowerPay export button."""
    coordinator: PowerPayCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities([PowerPayExportHistoryButton(coordinator, entry.entry_id)])


class PowerPayExportHistoryButton(PowerPayAccountEntity, ButtonEntity):
    """Write the session and payment history to a ZIP in the config directory."""

    _attr_translation_key = "export_history"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:file-export-outline"

    def __init__(self, coordinator: PowerPayCoordinator, entry_id: str) -> None:
        """Initialize the button."""
        super().__init__(coordinator, entry_id, "export_history")
        self._lock = asyncio.Lock()

    async def async_press(self) -> None:
        """Fetch the history and write the export."""
        if self._lock.locked():
            raise HomeAssistantError("A PowerPay export is already running")
        async with self._lock:
            try:
                async with asyncio.timeout(EXPORT_TIMEOUT):
                    history = await async_fetch_history(self.coordinator.client)
                path = await self.hass.async_add_executor_job(
                    write_history_archive,
                    self.hass.config.path(EXPORT_DIR),
                    history,
                    dt_util.get_default_time_zone(),
                )
            except (PowerPayAuthError, PowerPayConnectionError, TimeoutError) as err:
                raise HomeAssistantError(f"Could not read the PowerPay history: {err}") from err
            except OSError as err:
                raise HomeAssistantError(f"Could not write the PowerPay export: {err}") from err

        _LOGGER.info(
            "PowerPay export written: %s (%d sessions, %d payments)",
            path,
            len(history.sessions),
            len(history.payments),
        )
        incomplete = (
            ""
            if history.sessions_complete
            else " The session history was longer than the export limit and is cut off."
        )
        persistent_notification.async_create(
            self.hass,
            f"Saved `{path}` with {len(history.sessions)} sessions and "
            f"{len(history.payments)} payments.{incomplete}",
            title="PowerPay export",
            notification_id=f"powerpay_export_{self._entry_id}",
        )
