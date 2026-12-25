"""Platform for lock integration."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, ClassVar

from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.components.lock import LockEntity, LockEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from .const import (
    DOMAIN,
    LOCK_RELOCK_DELAY,
    SUBTYPE_DOORLOCK,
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
    """Set up BTicino locks based on config entry."""
    coordinator: BticinoIntercomCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    light_as_lock = entry.options.get("light_as_lock", False)

    entities: list[BticinoLock] = []
    for module_id, module_data in coordinator.data["modules"].items():
        subtype = get_module_subtype(module_data)
        if subtype == SUBTYPE_DOORLOCK:
            entities.append(BticinoLock(coordinator, module_id))
        elif subtype == SUBTYPE_STAIRCASE_LIGHT and light_as_lock:
            remove_replaced_entity(hass, LIGHT_DOMAIN, f"{entry.entry_id}_light_{module_id}")
            entities.append(BticinoLightAsLock(coordinator, module_id))

    async_add_entities(entities)


class BticinoLock(BticinoCommandEntity, LockEntity):
    """Representation of a BTicino lock."""

    _attr_supported_features = LockEntityFeature.OPEN
    _lock_state: ClassVar[dict[str, Any]] = {"lock": True}
    _unlock_state: ClassVar[dict[str, Any]] = {"lock": False}

    def __init__(self, coordinator: BticinoIntercomCoordinator, module_id: str) -> None:
        """Initialize the lock."""
        super().__init__(coordinator, module_id)
        self._attr_name = self._module.get("name", "Lock")
        self._attr_unique_id = f"{coordinator.entry.entry_id}_lock_{module_id}"
        self._attr_is_locked = self._polled_is_locked
        self._relock_canceller: Callable[[], None] | None = None
        self._last_unlocked: str | None = None

    @property
    def _polled_is_locked(self) -> bool:
        """Return the state the last poll reported."""
        return bool(self._module.get("lock", True))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Add the time of the last unlock sent from Home Assistant."""
        attributes = super().extra_state_attributes
        return {**attributes, "last_unlocked": self._last_unlocked} if self._last_unlocked else attributes

    async def async_unlock(self, **kwargs: Any) -> None:
        """Unlock: a pulse, so the lock shows locked again a few seconds later."""
        self._cancel_relock()
        # The pulse shows until its timer ends, and starts when the cloud says
        # that the door opens: that can take a while.
        self._relock_canceller = lambda: None
        await self._async_command(self._unlock_state, is_locked=False)
        self._cancel_relock()
        self._relock_canceller = async_call_later(self.hass, LOCK_RELOCK_DELAY, self._relock_callback)
        self._last_unlocked = datetime.now(UTC).isoformat()
        self.async_write_ha_state()

    async def async_open(self, **kwargs: Any) -> None:
        """Open (unlatch) the door: the same pulse."""
        await self.async_unlock(**kwargs)

    async def async_lock(self, **kwargs: Any) -> None:
        """Lock the door."""
        self._cancel_relock()
        await self._async_command(self._lock_state, is_locked=True)

    async def _async_command(self, state: dict[str, Any], *, is_locked: bool) -> None:
        """Show the new state at once, and the polled one again if the command does not finish."""
        self._attr_is_locked = is_locked
        self.async_write_ha_state()
        try:
            await self._async_send_state(state)
        except (HomeAssistantError, asyncio.CancelledError):
            self._cancel_relock()
            self._attr_is_locked = self._polled_is_locked
            self.async_write_ha_state()
            raise

    @callback
    def _handle_coordinator_update(self) -> None:
        """Take the polled state, unless an unlock pulse is showing."""
        if self._relock_canceller is None:
            self._attr_is_locked = self._polled_is_locked
        self.async_write_ha_state()

    @callback
    def _relock_callback(self, _now: datetime) -> None:
        """Show the lock as locked when the pulse is over."""
        self._relock_canceller = None
        self._attr_is_locked = True
        self.async_write_ha_state()

    @callback
    def _cancel_relock(self) -> None:
        if self._relock_canceller:
            self._relock_canceller()
            self._relock_canceller = None

    async def async_will_remove_from_hass(self) -> None:
        """Clean up timer when entity is removed."""
        self._cancel_relock()
        await super().async_will_remove_from_hass()


class BticinoLightAsLock(BticinoLock):
    """A door wired to the staircase light's relay: on opens it."""

    _lock_state: ClassVar[dict[str, Any]] = {"on": False}
    _unlock_state: ClassVar[dict[str, Any]] = {"on": True}

    def __init__(self, coordinator: BticinoIntercomCoordinator, module_id: str) -> None:
        """Initialize the light as lock."""
        super().__init__(coordinator, module_id)
        self._attr_name = f"{self._module.get('name', 'Door')} Lock"
        self._attr_unique_id = f"{coordinator.entry.entry_id}_light_as_lock_{module_id}"

    @property
    def _polled_is_locked(self) -> bool:
        """Return the state the last poll reported."""
        return self._module.get("status") != "on"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Say that this lock is a light."""
        return {**super().extra_state_attributes, "represented_as": "lock"}
