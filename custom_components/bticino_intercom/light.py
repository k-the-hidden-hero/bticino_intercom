"""Platform for light integration."""

from typing import Any, ClassVar

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DOMAIN,
    SUBTYPE_STAIRCASE_LIGHT,
)
from .coordinator import BticinoIntercomCoordinator
from .entity import BticinoCommandEntity
from .utils import get_module_subtype, remove_replaced_entity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BTicino lights based on config entry."""
    if entry.options.get("light_as_lock", False):
        return  # The lock platform represents them

    coordinator: BticinoIntercomCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    entities = []
    for module_id, module_data in coordinator.data["modules"].items():
        if get_module_subtype(module_data) == SUBTYPE_STAIRCASE_LIGHT:
            remove_replaced_entity(hass, LOCK_DOMAIN, f"{entry.entry_id}_light_as_lock_{module_id}")
            entities.append(BticinoLight(coordinator, module_id))

    async_add_entities(entities)


class BticinoLight(BticinoCommandEntity, LightEntity):
    """Representation of a BTicino light."""

    _attr_icon = "mdi:light-recessed"
    _attr_supported_color_modes: ClassVar[set[ColorMode]] = {ColorMode.ONOFF}
    _attr_color_mode = ColorMode.ONOFF

    def __init__(self, coordinator: BticinoIntercomCoordinator, module_id: str) -> None:
        """Initialize the light."""
        super().__init__(coordinator, module_id)
        self._attr_name = self._module.get("name", "Light")
        self._attr_unique_id = f"{coordinator.entry.entry_id}_light_{module_id}"
        self._attr_is_on = self._polled_is_on

    @property
    def _polled_is_on(self) -> bool:
        """Return the state the last poll reported."""
        return self._module.get("status") == "on"

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the light on."""
        await self._async_command(is_on=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the light off."""
        await self._async_command(is_on=False)

    async def _async_command(self, *, is_on: bool) -> None:
        """Show the new state at once, and the polled one again if the command fails."""
        self._attr_is_on = is_on
        self.async_write_ha_state()
        try:
            await self._async_send_state({"on": is_on})
        except HomeAssistantError:
            self._attr_is_on = self._polled_is_on
            self.async_write_ha_state()
            raise
        await self.coordinator.async_request_refresh()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_is_on = self._polled_is_on
        self.async_write_ha_state()
