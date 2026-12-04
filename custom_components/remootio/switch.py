"""Party mode switch. Holds the gate open until it is turned off."""
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import RemootioCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the party mode switch."""
    coordinator: RemootioCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([RemootioPartyModeSwitch(coordinator)])


class RemootioPartyModeSwitch(CoordinatorEntity[RemootioCoordinator], SwitchEntity):
    """Hold the primary output so the gate stays open.

    This is separate from the cover. Cover open and close stay momentary
    so a voice "open" does not latch the gate.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "party_mode"
    _attr_icon = "mdi:lock-open-variant"

    def __init__(self, coordinator: RemootioCoordinator) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self._attr_unique_id = (
            f"remootio_{coordinator.host.replace('.', '_')}_party_mode"
        )

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for device registry."""
        return self.coordinator.device_info

    @property
    def is_on(self) -> bool:
        """Return True while the output is held."""
        return self.coordinator.hold_active is True

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """End time when this integration started the hold."""
        until = self.coordinator.hold_until
        if until is None:
            return {}
        return {"hold_until": until}

    async def async_turn_on(self, **kwargs) -> None:
        """Send OPEN with the configured duration."""
        _LOGGER.debug("Party mode turned on")
        await self.coordinator.async_enable_party_mode()

    async def async_turn_off(self, **kwargs) -> None:
        """Close the gate. A hold still running is dropped by restarting the device."""
        _LOGGER.debug("Party mode turned off")
        await self.coordinator.async_disable_party_mode()
