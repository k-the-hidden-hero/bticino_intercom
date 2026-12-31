"""Tests for the BTicino sensor platform."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bticino_intercom.const import DOMAIN

from .conftest import BRIDGE_MAC, EXT_UNIT_MODULE_ID, HOME_ID


def _get_coordinator(hass: HomeAssistant, entry: MockConfigEntry):
    """Get the coordinator from hass data."""
    return hass.data[DOMAIN][entry.entry_id]["coordinator"]


async def test_sensor_entities_created(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test that expected sensor entities are created."""
    states = hass.states.async_entity_ids(SENSOR_DOMAIN)
    # last_event_type, last_call_timestamp, uptime, wifi, ws_status, local_ip
    assert len(states) >= 6


async def test_event_sensor_state(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test event sensor shows the latest event type."""
    # Find the last_event_type sensor
    states = hass.states.async_entity_ids(SENSOR_DOMAIN)
    event_entity = [s for s in states if "last_event_type" in s]
    assert len(event_entity) == 1

    state = hass.states.get(event_entity[0])
    assert state is not None
    # From our fixture data, the first subevent type is "missed_call"
    assert state.state == "missed_call"


async def test_event_sensor_attributes(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test event sensor has expected attributes."""
    states = hass.states.async_entity_ids(SENSOR_DOMAIN)
    event_entity = next(s for s in states if "last_event_type" in s)
    state = hass.states.get(event_entity)

    assert state.attributes.get("event_id") == "evt_1"
    assert state.attributes.get("event_module_id") == EXT_UNIT_MODULE_ID
    assert "snapshot_url" in state.attributes


async def test_event_sensor_updates_on_websocket(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test event sensor updates when coordinator gets a websocket event."""
    coordinator = _get_coordinator(hass, mock_setup_entry)
    states = hass.states.async_entity_ids(SENSOR_DOMAIN)
    event_entity = next(s for s in states if "last_event_type" in s)

    # Simulate a websocket call event (RTC offer format)
    message = {
        "push_type": "BNC1-rtc",
        "extra_params": {
            "device_id": BRIDGE_MAC,
            "session_id": "sess_test_001",
            "data": {
                "type": "offer",
                "session_description": {
                    "type": "call",
                    "module_id": EXT_UNIT_MODULE_ID,
                    "sdp": "v=0\r\n",
                },
            },
        },
    }
    await coordinator._process_websocket_event(message)
    coordinator.async_set_updated_data(coordinator.data)
    await hass.async_block_till_done()

    state = hass.states.get(event_entity)
    # After processing an "incoming_call" event, the sensor state should reflect it
    assert state.state == "incoming_call"


async def test_last_call_timestamp_sensor(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test last call timestamp sensor has a valid timestamp."""
    states = hass.states.async_entity_ids(SENSOR_DOMAIN)
    ts_entity = [s for s in states if "last_call_timestamp" in s]
    assert len(ts_entity) == 1

    state = hass.states.get(ts_entity[0])
    assert state is not None
    # Should be a valid ISO timestamp from the fixture data
    assert state.state != "unknown"
    assert state.state != "unavailable"


async def test_bridge_uptime_sensor(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test bridge uptime/last boot sensor."""
    states = hass.states.async_entity_ids(SENSOR_DOMAIN)
    boot_entity = [s for s in states if "last_boot" in s or "uptime" in s]
    assert len(boot_entity) == 1

    state = hass.states.get(boot_entity[0])
    assert state is not None
    # Now a timestamp sensor showing boot time, should be a valid ISO date
    assert state.state != "unknown"
    assert state.state != "unavailable"


async def test_bridge_wifi_strength_sensor(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test bridge WiFi strength sensor shows negative RSSI."""
    states = hass.states.async_entity_ids(SENSOR_DOMAIN)
    wifi_entity = [s for s in states if "wifi_strength" in s]
    assert len(wifi_entity) == 1

    state = hass.states.get(wifi_entity[0])
    assert state is not None
    # From fixture: wifi_strength = 65, should be made negative
    assert int(state.state) == -65


async def test_bridge_websocket_status_sensor(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test bridge websocket status sensor."""
    states = hass.states.async_entity_ids(SENSOR_DOMAIN)
    ws_entity = [s for s in states if "websocket_status" in s]
    assert len(ws_entity) == 1

    state = hass.states.get(ws_entity[0])
    assert state is not None
    assert state.state == "connected"


async def test_the_status_of_an_offline_bridge_and_of_one_that_is_back(
    hass: HomeAssistant, mock_setup_entry: MockConfigEntry
) -> None:
    """The cloud then says that it is not reachable, and nothing of its connection."""
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    [entity_id] = [s for s in hass.states.async_entity_ids("sensor") if "websocket_status" in s]
    status = coordinator.account.async_get_home_status
    online = status.return_value
    offline = {"status": "ok", "body": {"home": {"modules": [{"id": BRIDGE_MAC, "reachable": False}]}}}
    for answer, shown in ((offline, "disconnected"), (online, "connected")):
        status.return_value = answer
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).state == shown


async def test_bridge_local_ip_sensor(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test bridge local IP sensor."""
    states = hass.states.async_entity_ids(SENSOR_DOMAIN)
    ip_entity = [s for s in states if "local_ip" in s]
    assert len(ip_entity) == 1

    state = hass.states.get(ip_entity[0])
    assert state is not None
    assert state.state == "192.168.1.100"


async def test_sensor_unavailable_on_coordinator_failure(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
    mock_account,
) -> None:
    """Test sensors become unavailable when coordinator update fails."""
    coordinator = _get_coordinator(hass, mock_setup_entry)
    from pybticino.exceptions import ApiError

    mock_account.async_update_topology.side_effect = ApiError(500, "fail")
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    states = hass.states.async_entity_ids(SENSOR_DOMAIN)
    uptime_entity = [s for s in states if "uptime" in s]
    if uptime_entity:
        state = hass.states.get(uptime_entity[0])
        assert state.state == "unavailable"


def _call(call_type: str, time: int) -> dict[str, Any]:
    """A call as the cloud lists it."""
    return {
        "id": f"evt_{time}",
        "type": "outdoor",
        "time": time,
        "module_id": EXT_UNIT_MODULE_ID,
        "subevents": [{"type": call_type, "time": time, "session_id": f"session_{time}"}],
    }


def _connection(event_type: str, time: int) -> dict[str, Any]:
    """The bridge losing or finding the cloud, which the same list holds."""
    return {"id": f"evt_{time}", "type": event_type, "time": time, "module_id": BRIDGE_MAC}


async def _show(hass: HomeAssistant, entry: MockConfigEntry, **data: Any) -> None:
    """Give the sensors new coordinator data."""
    coordinator = _get_coordinator(hass, entry)
    coordinator.async_set_updated_data({**coordinator.data, **data})
    await hass.async_block_till_done()


def _state(hass: HomeAssistant, name: str):
    """Return the state of the sensor whose entity id holds this name."""
    [entity_id] = [s for s in hass.states.async_entity_ids(SENSOR_DOMAIN) if name in s]
    return hass.states.get(entity_id)


async def test_the_last_event_is_always_a_call(hass: HomeAssistant, mock_setup_entry: MockConfigEntry) -> None:
    """A bridge that loses the cloud must not look like a new event at the door."""
    events = [_connection("disconnection", 300), _connection("connection", 200), _call("accepted_call", 100)]

    await _show(hass, mock_setup_entry, events_history={HOME_ID: events})

    assert _state(hass, "last_event_type").state == "accepted_call"
    assert _state(hass, "last_event_type").attributes["event_id"] == "evt_100"
    assert _state(hass, "last_call_timestamp").state == datetime.fromtimestamp(100, UTC).isoformat()
    assert _state(hass, "calls").state == "1"
    assert _state(hass, "calls").attributes["answered"] == 1


@pytest.mark.parametrize(
    ("polled_time", "expected"),
    [(1700000400, "missed_call"), (1700000200, "accepted_call"), (1700000300, "accepted_call")],
)
async def test_the_last_event_is_the_newer_of_the_push_and_the_poll(
    hass: HomeAssistant, mock_setup_entry: MockConfigEntry, polled_time: int, expected: str
) -> None:
    """A push that never arrived must not leave the previous call on show for ever."""
    pushed = {
        "type": "accepted_call",
        "timestamp": datetime.fromtimestamp(1700000300, UTC),
        "time": 1700000300,
        "module_id": BRIDGE_MAC,
        "session_id": "pushed",
    }

    await _show(
        hass,
        mock_setup_entry,
        last_event=pushed,
        events_history={HOME_ID: [_call("missed_call", polled_time)]},
    )

    assert _state(hass, "last_event_type").state == expected


async def test_a_bridge_clock_ahead_does_not_put_last_call_in_the_future(
    hass: HomeAssistant, mock_setup_entry: MockConfigEntry
) -> None:
    """With the bridge 409 s ahead, last_call_timestamp is corrected and a newer push still wins."""
    coordinator = _get_coordinator(hass, mock_setup_entry)
    now = 1700000000
    coordinator.account.async_get_home_status.return_value = {
        "status": "ok",
        "time_server": now,
        "body": {"home": {"modules": [{"id": BRIDGE_MAC, "timestamp": now + 409, "reachable": True}]}},
    }
    coordinator.account.async_get_events.return_value = {
        "body": {"home": {"events": [_call("missed_call", now + 408)]}}
    }
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert _state(hass, "last_call_timestamp").state == datetime.fromtimestamp(now - 1, UTC).isoformat()
    # A new push 60 s later must beat the older polled call (which was raw now+408).
    pushed = {
        "type": "accepted_call",
        "timestamp": datetime.fromtimestamp(now + 60, UTC),
        "time": now + 60,
        "module_id": BRIDGE_MAC,
        "session_id": "pushed_after",
    }
    await _show(hass, mock_setup_entry, last_event=pushed)
    assert _state(hass, "last_event_type").state == "accepted_call"


async def test_a_push_without_the_device_time_counts_from_its_arrival(
    hass: HomeAssistant, mock_setup_entry: MockConfigEntry
) -> None:
    """RTC pushes carry no time of their own."""
    pushed = {"type": "terminated", "timestamp": datetime.fromtimestamp(1700000300, UTC), "time": None}

    await _show(hass, mock_setup_entry, last_event=pushed, events_history={HOME_ID: [_call("missed_call", 1700000200)]})

    assert _state(hass, "last_event_type").state == "terminated"


async def test_a_call_with_several_steps_shows_the_last_one(
    hass: HomeAssistant, mock_setup_entry: MockConfigEntry
) -> None:
    """One call lists its ring and its outcome: the outcome is what counts."""
    call = _call("incoming_call", 100)
    call["subevents"].append({"type": "missed_call", "time": 130})

    await _show(hass, mock_setup_entry, events_history={HOME_ID: [call]})

    assert _state(hass, "last_event_type").state == "missed_call"
    assert _state(hass, "calls").state == "1"
    assert _state(hass, "calls").attributes == {**_state(hass, "calls").attributes, "answered": 0, "missed": 1}


async def test_a_push_shows_its_session_and_its_pictures(
    hass: HomeAssistant, mock_setup_entry: MockConfigEntry
) -> None:
    """A push carries them as plain fields, not inside a step."""
    pushed = {
        "type": "incoming_call",
        "timestamp": datetime(2026, 12, 25, tzinfo=UTC),
        "session_id": "sess_push",
        "snapshot_url": "https://example.com/push.jpg",
    }

    await _show(hass, mock_setup_entry, last_event=pushed)

    attributes = _state(hass, "last_event_type").attributes
    assert attributes["session_id"] == "sess_push"
    assert attributes["snapshot_url"] == "https://example.com/push.jpg"


async def test_the_pictures_of_an_earlier_step_are_kept(hass: HomeAssistant, mock_setup_entry: MockConfigEntry) -> None:
    """The outcome may come without pictures: those of the ring still belong to the call."""
    call = _call("incoming_call", 100)
    call["subevents"][0]["snapshot"] = {"url": "https://example.com/ring.jpg", "expires_at": 1700100000}
    call["subevents"].append({"type": "missed_call", "time": 130})

    await _show(hass, mock_setup_entry, events_history={HOME_ID: [call]})

    for sensor in ("last_event_type", "last_call_timestamp"):
        assert _state(hass, sensor).attributes["snapshot_url"] == "https://example.com/ring.jpg"


async def test_the_last_boot_stays_put_between_reboots(
    hass: HomeAssistant, mock_setup_entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    """Now minus an uptime read minutes ago is a little different every time: that is no reboot."""

    async def _read(uptime: int) -> str:
        modules = _get_coordinator(hass, mock_setup_entry).data["modules"]
        bridge = {**modules[BRIDGE_MAC], "uptime": uptime}
        await _show(hass, mock_setup_entry, modules={**modules, BRIDGE_MAC: bridge})
        return _state(hass, "last_boot").state

    first = _state(hass, "last_boot").state

    freezer.tick(timedelta(minutes=9))
    assert await _read(3600 + 5 * 60) == first  # Read 4 minutes ago
    freezer.tick(timedelta(hours=2))
    assert await _read(3600 + 5 * 60) == first  # The cloud repeats an old reading
    assert await _read(60) != first  # Rebooted a minute ago


async def test_a_second_reboot_within_tolerance_moves_last_boot(
    hass: HomeAssistant, mock_setup_entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    """An uptime that went down is always a reboot, even within BOOT_TIME_TOLERANCE of the previous boot."""

    async def _read(uptime: int) -> str:
        modules = _get_coordinator(hass, mock_setup_entry).data["modules"]
        bridge = {**modules[BRIDGE_MAC], "uptime": uptime}
        await _show(hass, mock_setup_entry, modules={**modules, BRIDGE_MAC: bridge})
        return _state(hass, "last_boot").state

    # First reboot, polled 110 s later (e.g. 17:48:15 for a 17:46:25 boot).
    freezer.tick(timedelta(minutes=20))
    first_boot = await _read(110)

    # Cloud repeats the same reading 3 minutes later: not a reboot.
    freezer.tick(timedelta(minutes=3))
    assert await _read(110) == first_boot

    # Second reboot ~6 minutes after the first (within the 10-minute tolerance):
    # poll 2 minutes later (17:53:15) reports uptime 48 < 110.
    freezer.tick(timedelta(minutes=2))
    second_boot = await _read(48)
    assert second_boot == (datetime.fromisoformat(first_boot) + timedelta(minutes=6, seconds=2)).isoformat()

    # Cloud repeats uptime 48 later: stays at second_boot.
    freezer.tick(timedelta(minutes=20))
    assert await _read(48) == second_boot
