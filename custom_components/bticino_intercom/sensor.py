"""Platform for sensor integration."""

from datetime import datetime, timedelta
from typing import Any, ClassVar

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import SIGNAL_STRENGTH_DECIBELS_MILLIWATT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util.dt import utc_from_timestamp, utcnow

from .const import (
    DOMAIN,
    EVENT_TYPE_ACCEPTED_CALL,
    EVENT_TYPE_ANSWERED_ELSEWHERE,
    EVENT_TYPE_INCOMING_CALL,
    EVENT_TYPE_MISSED_CALL,
    EVENT_TYPE_TERMINATED,
)
from .coordinator import BticinoIntercomCoordinator
from .entity import BticinoEntity
from .utils import format_timestamp_iso, format_uptime_readable

# What the cloud lists as the steps of a call.
CALL_STEPS = (EVENT_TYPE_INCOMING_CALL, EVENT_TYPE_ACCEPTED_CALL, EVENT_TYPE_MISSED_CALL)

PICTURES = ("snapshot", "vignette")

CALL_ICONS = {
    EVENT_TYPE_INCOMING_CALL: "mdi:phone-incoming",
    EVENT_TYPE_ACCEPTED_CALL: "mdi:phone-check",
    EVENT_TYPE_ANSWERED_ELSEWHERE: "mdi:phone-check",
    EVENT_TYPE_MISSED_CALL: "mdi:phone-missed",
    EVENT_TYPE_TERMINATED: "mdi:phone-missed",
}

# The boot time is now minus an uptime that was read some minutes ago, so it
# moves a little at every poll. A real reboot moves it further than this.
BOOT_TIME_TOLERANCE = timedelta(minutes=10)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the BTicino sensor platform."""
    coordinator: BticinoIntercomCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    call_sensors = (BticinoEventSensor, BticinoLastCallTimestampSensor, BticinoCallCountSensor)
    bridge_sensors = (
        BticinoBridgeUptimeSensor,
        BticinoBridgeWifiStrengthSensor,
        BticinoBridgeWebsocketStatusSensor,
        BticinoBridgeLocalIpSensor,
    )
    async_add_entities(
        [
            *(sensor(coordinator, entry.entry_id) for sensor in call_sensors),
            *(sensor(coordinator, f"{entry.entry_id}_{coordinator.main_device_id}") for sensor in bridge_sensors),
        ]
    )


class BticinoSensor(BticinoEntity, SensorEntity):
    """A sensor of the bridge, worked out again at every coordinator update."""

    _unique_suffix: ClassVar[str]

    def __init__(self, coordinator: BticinoIntercomCoordinator, unique_prefix: str) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, coordinator.main_device_id)
        self._attr_unique_id = f"{unique_prefix}_{self._unique_suffix}"
        self._update_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_state()
        self.async_write_ha_state()

    def _update_state(self) -> None:
        """Work out the state and the attributes from the coordinator's data."""
        raise NotImplementedError


# --- Call sensors ---


def _call_time(event: dict[str, Any], step: dict[str, Any]) -> float:
    """Return when a call's step happened, as a Unix time."""
    time = step.get("time") or event.get("time") or event.get("timestamp") or 0
    return time.timestamp() if isinstance(time, datetime) else time


def _image_attributes(step: dict[str, Any]) -> dict[str, Any]:
    """Return the links to a call's pictures, and when they expire."""
    attributes = {}
    for kind in PICTURES:
        image = step.get(kind) or {}
        attributes[f"{kind}_url"] = image.get("url") or step.get(f"{kind}_url")  # Flat in a push
        attributes[f"{kind}_expires_at_iso"] = format_timestamp_iso(image.get("expires_at"))
    return attributes


def _without_none(attributes: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in attributes.items() if value is not None}


class BticinoCallSensor(BticinoSensor):
    """A sensor made from the calls among the cloud's last events."""

    def _polled_calls(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Return each polled call with its last step, latest call first.

        The cloud's list also holds other events, such as the bridge losing
        its connection.
        """
        calls = []
        for event in self.coordinator.data.get("events_history", {}).get(self.coordinator.home_id, []):
            steps = [step for step in event.get("subevents") or [] if step.get("type") in CALL_STEPS]
            if steps:
                steps.sort(key=lambda step: step.get("time") or 0)
                if self.coordinator.was_rejected(steps[-1].get("session_id")):
                    steps[-1] = {**steps[-1], "type": EVENT_TYPE_TERMINATED, "message": None}
                # The last step may come without the pictures taken at the ring
                pictures = {kind: step[kind] for step in steps for kind in PICTURES if step.get(kind)}
                calls.append((event, {**steps[-1], **pictures}))
        return sorted(calls, key=lambda call: _call_time(*call), reverse=True)


class BticinoEventSensor(BticinoCallSensor):
    """What happened in the last call."""

    _unique_suffix = "last_event_type"
    _attr_name = "Last Event Type"

    def _update_state(self) -> None:
        """Take the newer of the last push and the last polled call."""
        calls = self._polled_calls()[:1]
        if pushed := self.coordinator.data.get("last_event"):
            calls.insert(0, (pushed, pushed))  # First, so that it wins a tie
        if not calls:
            self._attr_native_value = None
            self._attr_extra_state_attributes = {}
            return

        event, step = max(calls, key=lambda call: _call_time(*call))
        self._attr_native_value = step.get("type")
        self._attr_extra_state_attributes = _without_none(
            {
                "timestamp_iso": format_timestamp_iso(_call_time(event, step)),
                "event_id": event.get("id"),
                "event_module_id": event.get("module_id"),
                "message": step.get("message"),
                "session_id": step.get("session_id"),
                "video_status": event.get("video_status"),
                **_image_attributes(step),
            }
        )

    @property
    def icon(self) -> str:
        """Return the icon to use in the frontend, dynamically."""
        return CALL_ICONS.get(self.native_value, "mdi:history")


class BticinoLastCallTimestampSensor(BticinoCallSensor):
    """When the last call was, among those the cloud lists."""

    _unique_suffix = "last_call_timestamp"
    _attr_name = "Last Call Timestamp"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:phone-clock"

    def _update_state(self) -> None:
        """Show the last polled call; without one, keep the call already shown."""
        calls = self._polled_calls()
        if not calls:
            return
        event, step = calls[0]
        self._attr_native_value = utc_from_timestamp(_call_time(event, step))
        self._attr_extra_state_attributes = _without_none(
            {
                "call_event_id": event.get("id"),
                "call_event_time_iso": format_timestamp_iso(event.get("time")),
                "call_module_id": event.get("module_id"),
                "subevent_type": step.get("type"),
                "subevent_time_iso": format_timestamp_iso(step.get("time")),
                "message": step.get("message"),
                "session_id": step.get("session_id"),
                "video_status": event.get("video_status"),
                **_image_attributes(step),
            }
        )


class BticinoCallCountSensor(BticinoCallSensor):
    """Counts the calls among the cloud's last events."""

    _unique_suffix = "call_count"
    _attr_name = "Calls"
    _attr_icon = "mdi:phone-log"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def _update_state(self) -> None:
        """Count the calls, and how each one ended."""
        steps = [step["type"] for _, step in self._polled_calls()]
        self._attr_native_value = len(steps)
        self._attr_extra_state_attributes = {
            "answered": steps.count(EVENT_TYPE_ACCEPTED_CALL),
            "missed": steps.count(EVENT_TYPE_MISSED_CALL),
        }


# --- Bridge status sensors ---


class BticinoBridgeUptimeSensor(BticinoSensor):
    """When the bridge last started."""

    _unique_suffix = "uptime"
    _attr_name = "Bridge Last Boot"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:timer-sand"
    _uptime: int | None = None

    def _update_state(self) -> None:
        """Turn the uptime into a boot time, and move it only for a reboot."""
        uptime = self._module.get("uptime")
        self._attr_extra_state_attributes = _without_none({"uptime_readable": format_uptime_readable(uptime)})
        if not isinstance(uptime, int) or uptime <= 0:
            self._uptime = self._attr_native_value = None
            return
        if uptime == self._uptime:
            return  # The same reading as before, only older
        rebooted = self._uptime is not None and uptime < self._uptime
        self._uptime = uptime
        boot_time = utcnow() - timedelta(seconds=uptime)
        shown = self._attr_native_value
        if shown is None or rebooted or abs(boot_time - shown) > BOOT_TIME_TOLERANCE:
            self._attr_native_value = boot_time


class BticinoBridgeWifiStrengthSensor(BticinoSensor):
    """Representation of the Bridge WiFi Strength."""

    _unique_suffix = "wifi_strength"
    _attr_name = "Bridge WiFi Strength"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:wifi"

    def _update_state(self) -> None:
        """Show the RSSI, which the cloud reports without its minus sign."""
        strength = self._module.get("wifi_strength")
        self._attr_native_value = -abs(strength) if isinstance(strength, int | float) else None


class BticinoBridgeWebsocketStatusSensor(BticinoSensor):
    """Whether the bridge is connected to the cloud."""

    _unique_suffix = "websocket_status"
    _attr_name = "Bridge WebSocket Status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = ["connected", "disconnected"]
    _attr_icon = "mdi:connection"

    def _update_state(self) -> None:
        """Show the connection the cloud reports.

        Of an offline bridge it only says that it is not reachable.
        """
        connected = self._module.get("reachable", True) and self._module.get("websocket_connected")
        self._attr_native_value = {True: "connected", False: "disconnected"}.get(connected)


class BticinoBridgeLocalIpSensor(BticinoSensor):
    """Representation of the Bridge Local IP Address."""

    _unique_suffix = "local_ip"
    _attr_name = "Bridge Local IP Address"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:ip-network-outline"

    def _update_state(self) -> None:
        """Show the address the bridge reports."""
        self._attr_native_value = self._module.get("local_ipv4")
