"""Button platform for BTicino Intercom: the key that the app shows on the live video (#57)."""

from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from pybticino.exceptions import PyBticinoException

from .const import DOMAIN
from .coordinator import BticinoIntercomCoordinator
from .entity import BticinoEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the button that opens the calling entrance."""
    async_add_entities([BticinoOpenEntranceButton(hass.data[DOMAIN][entry.entry_id]["coordinator"])])


class BticinoOpenEntranceButton(BticinoEntity, ButtonEntity):
    """Opens the door of the entrance that rings or shows its video.

    On some installations no lock module opens the street door. The bridge does,
    for the unit it has a session with, which may be one that is no module either.
    """

    _attr_translation_key = "open_entrance"
    _attr_icon = "mdi:door-open"

    def __init__(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Initialize the button."""
        super().__init__(coordinator, coordinator.main_device_id)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_open_entrance"

    @property
    def available(self) -> bool:
        """Return True while one entrance is in session: with two, the wrong door could open."""
        return super().available and len(self.coordinator.units_in_session) == 1

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return whose door it opens: an old notification may be about another call."""
        return {"calling_session_id": self.coordinator.calling_session_id}

    async def async_press(self) -> None:
        """Open the door."""
        try:
            await self.coordinator.account.async_open_entrance(
                self.coordinator.home_id, self._module_id, self.hass.config.time_zone
            )
        except PyBticinoException as err:
            raise self._error("command_failed", error=str(err)) from err
