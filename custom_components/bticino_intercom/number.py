"""Number platform for BTicino Intercom: how long the BNC3's timed modes last."""

import logging
from typing import ClassVar

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DEFAULT_DND_DURATION_MINUTES, DND_DURATION_STORE, DOMAIN
from .coordinator import BticinoIntercomCoordinator
from .entity import BticinoConfigEntity
from .switch import (
    DEFAULT_PROFESSIONAL_STUDIO_DURATION_MINUTES,
    PROFESSIONAL_STUDIO_DURATION_STORE,
    add_professional_studio_entities,
)
from .utils import get_bnc3_ids

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BTicino Intercom number entities from a config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: BticinoIntercomCoordinator = data["coordinator"]
    dnd_durations = data.setdefault(DND_DURATION_STORE, {})
    studio_durations = data.setdefault(PROFESSIONAL_STUDIO_DURATION_STORE, {})

    async_add_entities(
        BticinoDndDurationNumber(coordinator, module_id, dnd_durations)
        for module_id in get_bnc3_ids(coordinator.data["modules"])
    )
    add_professional_studio_entities(
        coordinator,
        async_add_entities,
        lambda module_id: BticinoStudioDurationNumber(coordinator, module_id, studio_durations),
    )


class BticinoDurationNumber(BticinoConfigEntity, RestoreEntity, NumberEntity):
    """Duration in minutes of a BNC3 timed mode, kept in Home Assistant only."""

    _attr_icon = "mdi:timer-outline"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 1
    _attr_native_max_value = 1440
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _label: ClassVar[str]
    _unique_suffix: ClassVar[str]
    _default_minutes: ClassVar[int]

    def __init__(self, coordinator: BticinoIntercomCoordinator, module_id: str, durations: dict[str, int]) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator, module_id)
        self._durations = durations
        self._attr_name = f"{self._module.get('name')} {self._label}"
        self._attr_unique_id = f"{coordinator.home_id}_{module_id}_{self._unique_suffix}"

    @property
    def available(self) -> bool:
        """Return True: no cloud is involved, and Home Assistant restores only a state it can read."""
        return True

    @property
    def native_value(self) -> int:
        """Return the minutes the timed mode will last."""
        return self._durations.get(self._module_id, self._default_minutes)

    async def async_added_to_hass(self) -> None:
        """Restore the duration set before the restart."""
        await super().async_added_to_hass()
        if (restored := await self.async_get_last_state()) is None:
            return
        try:
            self._durations[self._module_id] = int(float(restored.state))
        except ValueError:
            _LOGGER.warning("Could not restore %s from %s", self.entity_id, restored.state)

    async def async_set_native_value(self, value: float) -> None:
        """Set the duration."""
        self._durations[self._module_id] = int(value)
        self.coordinator.async_update_listeners()


class BticinoDndDurationNumber(BticinoDurationNumber):
    """How long the select's "temporarily muted" lasts (#71)."""

    _label = "Do Not Disturb Duration"
    _unique_suffix = "dnd_duration"
    _default_minutes = DEFAULT_DND_DURATION_MINUTES


class BticinoStudioDurationNumber(BticinoDurationNumber):
    """How long professional studio mode lasts."""

    _label = "Professional Studio Duration"
    _unique_suffix = "professional_studio_duration"
    _default_minutes = DEFAULT_PROFESSIONAL_STUDIO_DURATION_MINUTES
