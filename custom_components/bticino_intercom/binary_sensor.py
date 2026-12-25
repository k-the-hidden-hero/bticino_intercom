"""Platform for binary sensor integration."""

import logging
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    EVENT_CALL,
    SIGNAL_CALL_RECEIVED,
    SUBTYPE_DOORLOCK,
    SUBTYPE_EXTERNAL_UNIT,
)
from .coordinator import BticinoIntercomCoordinator
from .entity import BticinoEntity
from .utils import cleanup_orphaned_entities, get_module_subtype

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BTicino binary sensor platform."""
    coordinator: BticinoIntercomCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = []
    if coordinator.data and "modules" in coordinator.data:
        _LOGGER.debug("Binary Sensor Setup: Found %d modules in coordinator data.", len(coordinator.data["modules"]))
        for module_id, module_data in coordinator.data["modules"].items():
            subtype = get_module_subtype(module_data)

            if subtype == SUBTYPE_EXTERNAL_UNIT:
                _LOGGER.debug("Found external unit module: %s", module_id)
                entities.append(BticinoCallBinarySensor(coordinator, module_id))
            elif subtype:
                _LOGGER.debug(
                    "Binary Sensor Setup: Module %s subtype '%s' did not match expected external unit subtype.",
                    module_id,
                    subtype,
                )

    # Add bridge "busy" sensor if bridge is available
    if coordinator.main_device_id:
        entities.append(BticinoBridgeBusySensor(coordinator))

    if not entities:
        _LOGGER.debug("No BTicino binary sensor modules found")

    cleanup_orphaned_entities(hass, entry.entry_id, "binary_sensor", entities)
    async_add_entities(entities)


class BticinoCallBinarySensor(BticinoEntity, BinarySensorEntity):
    """Representation of a BTicino call sensor."""

    _attr_device_class = BinarySensorDeviceClass.SOUND
    _attr_icon = "mdi:doorbell-video"
    _attr_is_on = False

    def __init__(self, coordinator: BticinoIntercomCoordinator, module_id: str) -> None:
        """Initialize the call sensor."""
        super().__init__(coordinator, module_id)
        self._ringing: dict[str, Any] = {}
        self._attr_unique_id = f"{coordinator.entry.entry_id}_call_{module_id}"
        module_data = coordinator.data.get("modules", {}).get(module_id, {})
        entity_name = module_data.get("name")

        self._associated_lock_ids: list[str] = []
        found_locks_data: list[dict[str, Any]] = []

        if self._bridge_id:
            for other_module_id, other_module_data in coordinator.data.get("modules", {}).items():
                if (
                    other_module_data.get("bridge") == self._bridge_id
                    and get_module_subtype(other_module_data) == SUBTYPE_DOORLOCK
                ):
                    self._associated_lock_ids.append(other_module_id)
                    found_locks_data.append(other_module_data)

        if (not entity_name or entity_name == module_id) and len(found_locks_data) == 1:
            lock_name = found_locks_data[0].get("name")
            if lock_name and lock_name != found_locks_data[0].get("id"):
                entity_name = lock_name

        if not entity_name or entity_name == module_id:
            entity_name = "Call"

        self._attr_name = entity_name
        self._update_state()

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        if not self.coordinator.last_update_success:
            return False
        return self._attr_available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return entity specific state attributes."""
        return {**self._attr_extra_state_attributes, "ringing": self._ringing.copy() if self.is_on else None}

    def _update_state(self) -> None:
        """Update the state of the binary sensor."""
        if not self.coordinator.data:
            self._attr_available = False
            return

        module_data = self.coordinator.data.get("modules", {}).get(self._module_id)
        if not module_data:
            self._attr_available = False
            self._attr_extra_state_attributes = {}
            return
        else:
            self._attr_available = module_data.get("reachable", True)

        attrs: dict[str, Any] = {
            # the module lets a frontend pair this sensor with its camera:
            # every entity of the home shares the bridge device
            "module_id": self._module_id,
            "reachable": module_data.get("reachable"),
        }

        self._attr_extra_state_attributes = {k: v for k, v in attrs.items() if v is not None}

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_state()
        super()._handle_coordinator_update()

    @callback
    def _handle_call_received(self, state: bool, module_id: str | None) -> None:
        """Turn on when the unit rings, off when the coordinator says the ring is over."""
        if module_id != self._module_id:
            return
        if not state or not self.is_on:
            self._ringing = {}
        self._attr_is_on = state
        self.async_write_ha_state()

    @callback
    def _handle_call_event(self, event: Event) -> None:
        """Publish what is known about the current ring."""
        data = event.data
        if (
            not self.is_on
            or data.get("entry_id") != self.coordinator.entry.entry_id
            or data.get("module_id") != self._module_id
        ):
            return
        session_id = data.get("session_id")
        if data["type"] == "ring":
            self._ringing = {"session_id": session_id} if session_id else {}
        elif data["type"] == "snapshot" and self._ringing.get("session_id") == session_id:
            # Only now can the camera entities serve the photo.
            self._ringing |= {key: data[key] for key in ("snapshot_url", "vignette_url") if data.get(key)}
        else:
            return
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Register callbacks when entity is added."""
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_CALL_RECEIVED, self._handle_call_received))
        self.async_on_remove(self.hass.bus.async_listen(EVENT_CALL, self._handle_call_event))


class BticinoBridgeBusySensor(CoordinatorEntity[BticinoIntercomCoordinator], BinarySensorEntity):
    """Indicates whether the intercom is busy (active call in progress)."""

    _attr_device_class = BinarySensorDeviceClass.OCCUPANCY
    _attr_has_entity_name = True
    _attr_icon = "mdi:phone-in-talk"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: BticinoIntercomCoordinator) -> None:
        """Initialize the busy sensor."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_bridge_busy"
        self._attr_name = "Bridge Busy"
        self._attr_is_on = self._get_busy_state()

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info linking to the main bridge device."""
        device_name = (
            f"BTicino Intercom - {self.coordinator.home_name}" if self.coordinator.home_name else "BTicino Intercom"
        )
        bridge_module_data = self.coordinator.data.get("modules", {}).get(self.coordinator.main_device_id)
        model = bridge_module_data.get("type") if bridge_module_data else None
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.main_device_id)},
            name=device_name,
            manufacturer="BTicino",
            model=model,
        )

    def _get_busy_state(self) -> bool:
        """Get the busy state from coordinator data."""
        if not self.coordinator.data:
            return False
        bridge_data = self.coordinator.data.get("modules", {}).get(self.coordinator.main_device_id, {})
        return bool(bridge_data.get("busy", False))

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._attr_is_on = self._get_busy_state()
        self.async_write_ha_state()
