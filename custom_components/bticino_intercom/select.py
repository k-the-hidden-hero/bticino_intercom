"""Select platform for BTicino Intercom: the BNC3 ringtone mute mode (#71).

The Home + Security app offers three ringtone modes on a Classe 300X. They are
``dnd_mode`` values in the module's do-not-disturb config, as verified on the
device in #71:

    0  ringtone on
    1  temporarily muted, until ``dnd_end_time_duration`` (Unix ms)
    3  always muted

The app also has a schedule (mode 2 with days and times). Writing it was not
confirmed to work, so it is not offered; a device in that mode shows no option
and exposes the raw ``dnd_mode`` instead.
"""

from typing import Any, ClassVar

from homeassistant.components.select import SelectEntity
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DEFAULT_DND_DURATION_MINUTES, DND_DURATION_STORE, DOMAIN
from .coordinator import BticinoIntercomCoordinator
from .entity import BticinoConfigEntity
from .utils import get_bnc3_ids, remove_replaced_entity

OPTION_RINGTONE_ON = "ringtone_on"
OPTION_TEMPORARILY_MUTED = "temporarily_muted"
OPTION_ALWAYS_MUTED = "always_muted"

_MODE_BY_OPTION = {
    OPTION_RINGTONE_ON: 0,
    OPTION_TEMPORARILY_MUTED: 1,
    OPTION_ALWAYS_MUTED: 3,
}
_OPTION_BY_MODE = {mode: option for option, mode in _MODE_BY_OPTION.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the ringtone mode select for every BNC3 module."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator: BticinoIntercomCoordinator = data["coordinator"]
    durations = data.setdefault(DND_DURATION_STORE, {})

    entities = []
    for module_id in get_bnc3_ids(coordinator.data["modules"]):
        # 2.0.4-rc1 had an "Immediate Do Not Disturb" switch for the same
        # setting; this select replaces it.
        remove_replaced_entity(hass, SWITCH_DOMAIN, f"{coordinator.home_id}_{module_id}_dnd_immediate")
        entities.append(BticinoDoNotDisturbSelect(coordinator, module_id, durations))
    async_add_entities(entities)


class BticinoDoNotDisturbSelect(BticinoConfigEntity, SelectEntity):
    """Ringtone mode of a BNC3 indoor unit."""

    _attr_icon = "mdi:bell-cog-outline"
    _attr_translation_key = "do_not_disturb"
    _attr_options: ClassVar[list[str]] = list(_MODE_BY_OPTION)
    _config_key = "do_not_disturb"

    def __init__(self, coordinator: BticinoIntercomCoordinator, module_id: str, durations: dict[str, int]) -> None:
        """Initialize the select."""
        super().__init__(coordinator, module_id)
        self._durations = durations
        self._attr_name = f"{self._module.get('name')} Do Not Disturb"
        self._attr_unique_id = f"{coordinator.home_id}_{module_id}_dnd_mode"

    @property
    def current_option(self) -> str | None:
        """Return the option the config describes, or None for one not offered."""
        if self._config.get("dnd_enabled") is not True:
            return OPTION_RINGTONE_ON
        return _OPTION_BY_MODE.get(self._config.get("dnd_mode"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the raw mode, and when a temporary mute ends."""
        attributes = {**super().extra_state_attributes, "dnd_mode": self._config.get("dnd_mode")}
        end_ms = self._config.get("dnd_end_time_duration")
        if self.current_option == OPTION_TEMPORARILY_MUTED and isinstance(end_ms, int | float):
            attributes["muted_until"] = dt_util.utc_from_timestamp(end_ms / 1000).isoformat()
        return attributes

    async def async_select_option(self, option: str) -> None:
        """Write the chosen mode."""
        dnd_config: dict[str, Any] = {"dnd_mode": _MODE_BY_OPTION[option], "dnd_enabled": True}
        if option == OPTION_TEMPORARILY_MUTED:
            minutes = self._durations.get(self._module_id, DEFAULT_DND_DURATION_MINUTES)
            now_ms = int(dt_util.utcnow().timestamp() * 1000)
            dnd_config["dnd_duration"] = minutes
            dnd_config["dnd_end_time_duration"] = now_ms + minutes * 60_000
        await self._async_write_config(dnd_config)
