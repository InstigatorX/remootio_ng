"""Native Party Mode with independent state and explicit commands."""
from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import RemootioCoordinator
from .native import PartyModeUnavailable


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the party mode switch."""
    coordinator: RemootioCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([RemootioPartyModeSwitch(coordinator)])


class RemootioPartyModeSwitch(CoordinatorEntity[RemootioCoordinator], SwitchEntity):
    """Preserve the existing entity ID without falling back to a relay."""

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
    def should_poll(self) -> bool:
        """Avoid polling a missing native transport."""
        return self.coordinator.party_mode.configured

    @property
    def available(self) -> bool:
        """The public API and native connection have independent health."""
        return self.coordinator.party_mode.state is not None

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.party_mode.state

    async def async_update(self) -> None:
        """Poll the native client independently of the cover coordinator."""
        if self.should_poll:
            try:
                await self.coordinator.party_mode.refresh()
            except PartyModeUnavailable:
                # The next entity state write publishes unavailable.
                return

    async def _set_mode(self, enabled: bool) -> None:
        try:
            await self.coordinator.party_mode.set_enabled(enabled)
        except PartyModeUnavailable as exc:
            raise HomeAssistantError(str(exc)) from exc
        finally:
            self.coordinator.async_update_listeners()

    async def async_turn_on(self, **kwargs) -> None:
        """Request native Party Mode."""
        await self._set_mode(True)

    async def async_turn_off(self, **kwargs) -> None:
        """Restore normal operation without commanding motion."""
        await self._set_mode(False)
