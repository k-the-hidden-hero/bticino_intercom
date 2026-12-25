"""Number platform for BTicino Intercom."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import PlatformNotReady
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from pybticino.exceptions import PyBticinoException

from .const import DEFAULT_DND_DURATION_MINUTES, DND_DURATION_STORE, DOMAIN

_LOGGER = logging.getLogger(__name__)

DEFAULT_PROFESSIONAL_STUDIO_DURATION_MINUTES = 60
MIN_DURATION_MINUTES = 1
MAX_DURATION_MINUTES = 1440
STEP_DURATION_MINUTES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BTicino Intercom number entities from a config entry."""

    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]

    professional_studio_duration_minutes = data.setdefault(
        "professional_studio_duration_minutes",
        {},
    )
    dnd_duration_minutes = data.setdefault(DND_DURATION_STORE, {})

    entities: list[NumberEntity] = []

    for home in coordinator.account.homes.values():
        for module in home.modules:
            if module.type != "BNC3":
                continue

            # How long the select's "temporarily muted" lasts (#71).
            entities.append(
                BticinoDurationNumber(
                    coordinator=coordinator,
                    home_id=home.id,
                    module_id=module.id,
                    module_type=module.type,
                    label=f"{module.name} Do Not Disturb Duration",
                    unique_suffix="dnd_duration",
                    duration_store=dnd_duration_minutes,
                    default_minutes=DEFAULT_DND_DURATION_MINUTES,
                )
            )

            try:
                professional_studio = await coordinator.account.async_get_professional_studio_config(
                    home_id=home.id,
                    module_id=module.id,
                )
            except PyBticinoException as err:
                raise PlatformNotReady(f"Could not read the settings of {module.name}: {err}") from err

            if isinstance(professional_studio, dict) and professional_studio.get("ps_enabled") is True:
                key = f"{home.id}_{module.id}"

                professional_studio_duration_minutes.setdefault(
                    key,
                    DEFAULT_PROFESSIONAL_STUDIO_DURATION_MINUTES,
                )

                entities.append(
                    BticinoDurationNumber(
                        coordinator=coordinator,
                        home_id=home.id,
                        module_id=module.id,
                        module_type=module.type,
                        label=f"{module.name} Professional Studio Duration",
                        unique_suffix="professional_studio_duration",
                        duration_store=professional_studio_duration_minutes,
                        default_minutes=DEFAULT_PROFESSIONAL_STUDIO_DURATION_MINUTES,
                    )
                )

    async_add_entities(entities)


class BticinoDurationNumber(NumberEntity, RestoreEntity):
    """Duration in minutes of a BNC3 timed mode (Professional Studio, temporary mute)."""

    _attr_icon = "mdi:timer-outline"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = MIN_DURATION_MINUTES
    _attr_native_max_value = MAX_DURATION_MINUTES
    _attr_native_step = STEP_DURATION_MINUTES
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_should_poll = False

    def __init__(
        self,
        coordinator: Any,
        home_id: str,
        module_id: str,
        module_type: str,
        label: str,
        unique_suffix: str,
        duration_store: dict[str, int],
        default_minutes: int,
    ) -> None:
        """Initialize the number entity."""

        self.coordinator = coordinator
        self.account = coordinator.account

        self.home_id = home_id
        self.module_id = module_id
        self.module_type = module_type
        self.duration_store = duration_store
        self.duration_key = f"{home_id}_{module_id}"
        self._default_minutes = default_minutes

        self._attr_name = label
        self._attr_unique_id = f"{home_id}_{module_id}_{unique_suffix}"

        self._attr_native_value = self.duration_store.get(self.duration_key, default_minutes)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for this entity."""
        return DeviceInfo(identifiers={(DOMAIN, self.coordinator.main_device_id)})

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes."""
        return {
            "home_id": self.home_id,
            "module_id": self.module_id,
            "module_type": self.module_type,
        }

    async def async_added_to_hass(self) -> None:
        """Restore previous duration value."""

        restored_state = await self.async_get_last_state()

        if restored_state is None:
            self._set_duration_value(self.duration_store.get(self.duration_key, self._default_minutes))
            return

        try:
            restored_value = int(float(restored_state.state))
        except (TypeError, ValueError):
            _LOGGER.warning("Could not restore %s from %s", self.entity_id, restored_state.state)
            restored_value = self._default_minutes

        self._set_duration_value(restored_value)

    async def async_set_native_value(self, value: float) -> None:
        """Set the duration."""

        self._set_duration_value(value)
        self.async_write_ha_state()

    def _set_duration_value(self, value: float | int) -> None:
        """Store duration value."""

        try:
            duration = int(value)
        except (TypeError, ValueError):
            duration = self._default_minutes

        duration = max(MIN_DURATION_MINUTES, min(MAX_DURATION_MINUTES, duration))

        self.duration_store[self.duration_key] = duration
        self._attr_native_value = duration
