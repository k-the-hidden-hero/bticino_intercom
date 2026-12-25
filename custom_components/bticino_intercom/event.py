"""Platform for doorbell event integration."""

import logging
from typing import ClassVar

from homeassistant.components.event import DoorbellEventType, EventDeviceClass, EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_CALL_RECEIVED, SUBTYPE_EXTERNAL_UNIT
from .coordinator import BticinoIntercomCoordinator
from .entity import BticinoEntity
from .utils import cleanup_orphaned_entities, get_module_subtype

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BTicino event platform."""
    coordinator: BticinoIntercomCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = []
    if coordinator.data and "modules" in coordinator.data:
        for module_id, module_data in coordinator.data["modules"].items():
            if get_module_subtype(module_data) == SUBTYPE_EXTERNAL_UNIT:
                entities.append(BticinoDoorbellEvent(coordinator, module_id))

    cleanup_orphaned_entities(hass, entry.entry_id, "event", entities)
    async_add_entities(entities)


class BticinoDoorbellEvent(BticinoEntity, EventEntity):
    """Event entity for BTicino doorbell ring."""

    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types: ClassVar[list[str]] = [DoorbellEventType.RING]
    _attr_icon = "mdi:doorbell-video"

    def __init__(self, coordinator: BticinoIntercomCoordinator, module_id: str) -> None:
        """Initialize the doorbell event entity."""
        super().__init__(coordinator, module_id)
        self._attr_unique_id = f"{coordinator.entry.entry_id}_doorbell_event_{module_id}"
        module_data = coordinator.data.get("modules", {}).get(module_id, {})
        self._attr_name = module_data.get("name") or "Doorbell"
        # Lets a card match this doorbell to the unit's camera before any ring.
        self._attr_extra_state_attributes = {"module_id": module_id}

    @callback
    def _handle_call_received(self, state: bool, module_id: str | None, session_id: str | None = None) -> None:
        """Handle the dispatcher signal for incoming calls."""
        if module_id == self._module_id and state:
            _LOGGER.debug("Doorbell event triggered for %s", self.entity_id)
            self._trigger_event(DoorbellEventType.RING, {"module_id": module_id})
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Register for call events."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_CALL_RECEIVED,
                self._handle_call_received,
            )
        )
