"""Switch platform for BTicino Intercom: the BNC3 professional studio mode."""

from collections.abc import Callable
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import BticinoIntercomCoordinator
from .entity import BticinoConfigEntity

DEFAULT_PROFESSIONAL_STUDIO_DURATION_MINUTES = 60
PROFESSIONAL_STUDIO_DURATION_STORE = "professional_studio_duration_minutes"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BTicino Intercom switches from a config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: BticinoIntercomCoordinator = data["coordinator"]
    durations = data.setdefault(PROFESSIONAL_STUDIO_DURATION_STORE, {})
    add_professional_studio_entities(
        coordinator,
        async_add_entities,
        lambda module_id: BticinoProfessionalStudioSwitch(coordinator, module_id, durations),
    )


def add_professional_studio_entities(
    coordinator: BticinoIntercomCoordinator,
    async_add_entities: AddEntitiesCallback,
    create: Callable[[str], Entity],
) -> None:
    """Add an entity for each unit with professional studio set up, now or later.

    A unit without it may only mean that the configs could not be read this
    time, so every poll looks again.
    """
    added: set[str] = set()

    @callback
    def _add_new() -> None:
        new = {
            module_id
            for module_id, config in coordinator.data["configs"].items()
            if (config.get("professional_studio") or {}).get("ps_enabled") is True
        } - added
        if new:
            added.update(new)
            async_add_entities([create(module_id) for module_id in new])

    _add_new()
    coordinator.entry.async_on_unload(coordinator.async_add_listener(_add_new))


class BticinoProfessionalStudioSwitch(BticinoConfigEntity, SwitchEntity):
    """Switch for BTicino professional studio mode."""

    _attr_icon = "mdi:account-tie-voice"
    _config_key = "professional_studio"

    def __init__(self, coordinator: BticinoIntercomCoordinator, module_id: str, durations: dict[str, int]) -> None:
        """Initialize the switch."""
        super().__init__(coordinator, module_id)
        self._durations = durations
        self._attr_name = f"{self._module.get('name')} Professional Studio"
        self._attr_unique_id = f"{coordinator.home_id}_{module_id}_professional_studio"

    @property
    def available(self) -> bool:
        """Return True while the feature is set up on the device."""
        return super().available and self._config.get("ps_enabled") is True

    @property
    def is_on(self) -> bool:
        """Return true if professional studio mode is active."""
        return self._config.get("ps_mode") == 1

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the duration of the next activation and the raw config."""
        return {
            **super().extra_state_attributes,
            "duration_minutes": self._duration_minutes,
            **{key: self._config.get(key) for key in ("ps_enabled", "ps_mode", "ps_end_time_duration")},
        }

    @property
    def _duration_minutes(self) -> int:
        """Return the minutes set on the duration number."""
        return self._durations.get(self._module_id, DEFAULT_PROFESSIONAL_STUDIO_DURATION_MINUTES)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable professional studio mode."""
        now_ms = int(dt_util.utcnow().timestamp() * 1000)
        await self._async_write_config(
            {
                "ps_duration": 1,
                "ps_end_time_duration": now_ms + self._duration_minutes * 60_000,
                "ps_enabled": True,
                "ps_mode": 1,
            }
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable professional studio mode."""
        await self._async_write_config({"ps_mode": 0, "ps_enabled": True})
