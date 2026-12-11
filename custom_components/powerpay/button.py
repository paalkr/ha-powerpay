"""Export PowerPay account history on demand."""

from __future__ import annotations

import asyncio

from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError

from .api import PowerPayAuthError, PowerPayConnectionError
from .const import DOMAIN
from .entity import PowerPayAccountEntity
from .history_export import async_fetch_history, write_history_archive


async def async_setup_entry(hass, entry, async_add_entities):
    """Add one export button for the PowerPay account."""
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    async_add_entities([PowerPayHistoryExportButton(coordinator, entry.entry_id)])


class PowerPayHistoryExportButton(PowerPayAccountEntity, ButtonEntity):
    """Save an export within the Home Assistant configuration directory."""

    _attr_translation_key = "export_history"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:download"

    def __init__(self, coordinator, entry_id):
        super().__init__(coordinator, entry_id, "export_history")
        self._export_lock = asyncio.Lock()

    async def async_press(self):
        """Export using the configured client with no outlet actions."""
        if self._export_lock.locked():
            raise HomeAssistantError("A PowerPay history export is already running")
        async with self._export_lock:
            try:
                async with asyncio.timeout(120):
                    history = await async_fetch_history(self.coordinator.client)
                path = await self.hass.async_add_executor_job(
                    write_history_archive, self.hass.config.path("powerpay_exports"), history
                )
            except (PowerPayAuthError, PowerPayConnectionError, TimeoutError) as err:
                raise HomeAssistantError("PowerPay could not return the account history") from err
            except OSError as err:
                raise HomeAssistantError(
                    "Home Assistant could not save the PowerPay export"
                ) from err

        incomplete = [name for name, end in history.paging.items() if end != "end_of_history"]
        note = (
            f" The end of the history could not be verified for {', '.join(incomplete)}."
            if incomplete
            else ""
        )
        persistent_notification.async_create(
            self.hass,
            f"Saved `{path}` in the configuration directory. "
            f"{len(history.sessions)} sessions and {len(history.payments)} payments.{note}",
            title="PowerPay history export",
            notification_id=f"powerpay_export_{self._entry_id}",
        )
