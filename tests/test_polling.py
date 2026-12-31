"""Tests for what one 5-minute poll reads, and for what a failed read does to it."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pybticino.exceptions import ApiError, AuthError

from custom_components.bticino_intercom.const import DOMAIN
from custom_components.bticino_intercom.coordinator import (
    MAX_CONSECUTIVE_TRANSIENT_ERRORS,
    TOPOLOGY_REFRESH_INTERVAL,
    BticinoIntercomCoordinator,
)

from .conftest import BRIDGE_MAC, DOORLOCK_ID, EXTERNAL_UNIT_ID, HOME_ID, SESSION_ID, STAIRCASE_LIGHT_ID

OTHER_HOME_ID = "fedcba9876543210fedcba98"
OTHER_BRIDGE_MAC = "00:03:50:00:00:02"
CONFIGS = {
    "do_not_disturb": {"dnd_enabled": True, "dnd_mode": 0},
    "professional_studio": {"ps_enabled": True, "ps_mode": 1},
}


@pytest.fixture
def polled(coordinator: BticinoIntercomCoordinator, mock_account: AsyncMock) -> BticinoIntercomCoordinator:
    """A coordinator whose account answers every read."""
    coordinator.account = mock_account
    return coordinator


def _make_bnc3(account: AsyncMock) -> None:
    """Turn the bridge into a Classe 300X, and put another one in a second home."""
    bridge = next(m for m in account.homes[HOME_ID].modules if m.id == BRIDGE_MAC)
    bridge.raw_data["type"] = "BNC3"  # The status answer shares this dict
    other = MagicMock(id=OTHER_BRIDGE_MAC, raw_data={"id": OTHER_BRIDGE_MAC, "type": "BNC3"})
    account.homes[OTHER_HOME_ID] = MagicMock(id=OTHER_HOME_ID, modules=[other], raw_data={"id": OTHER_HOME_ID})
    account.async_get_module_configs.return_value = {
        "status": "ok",
        "body": {"home": {"id": HOME_ID, "modules": [{"id": BRIDGE_MAC, **CONFIGS}]}},
    }


async def test_the_first_poll_names_the_device_after_the_home(polled: BticinoIntercomCoordinator) -> None:
    """Entities only link to the device, so its first registration must carry the home's name."""
    polled._home_name = None

    await polled._async_update_data()

    [device] = dr.async_entries_for_config_entry(dr.async_get(polled.hass), polled.entry.entry_id)
    assert device.identifiers == {(DOMAIN, BRIDGE_MAC)}
    assert device.name == "BTicino Intercom - Test Home"
    assert device.model == "BNC1"
    assert device.sw_version == "1.2.3"


async def test_a_failed_events_read_keeps_the_last_events(
    polled: BticinoIntercomCoordinator, mock_events_history: list[dict[str, Any]]
) -> None:
    """The calls must not drop to 0 for one poll and come back at the next."""
    polled.data = await polled._async_update_data()
    polled.account.async_get_events.side_effect = ApiError(500, "Server down")

    data = await polled._async_update_data()

    assert data["events_history"] == {HOME_ID: mock_events_history}
    assert polled._consecutive_transient_errors == 0


async def test_a_failed_status_read_alone_is_not_a_failed_poll(polled: BticinoIntercomCoordinator) -> None:
    """The events were read, so the cloud is there."""
    polled.data = await polled._async_update_data()
    polled.account.async_get_home_status.side_effect = ApiError(500, "Server down")

    data = await polled._async_update_data()

    assert data["modules"][BRIDGE_MAC]["reachable"] is True
    assert polled._consecutive_transient_errors == 0


async def test_an_outage_is_noticed_while_the_topology_is_fresh(polled: BticinoIntercomCoordinator) -> None:
    """Status and events failing together is an outage, topology or not: 3 polls, not 70 minutes."""
    polled.data = await polled._async_update_data()
    polled.account.async_get_home_status.side_effect = ApiError(503, "Unavailable")
    polled.account.async_get_events.side_effect = ApiError(0, "Cannot connect")

    for _ in range(MAX_CONSECUTIVE_TRANSIENT_ERRORS - 1):
        assert await polled._async_update_data() is polled.data
    with pytest.raises(UpdateFailed):
        await polled._async_update_data()

    assert polled.account.async_update_topology.await_count == 1


async def test_the_configs_are_read_once_per_poll_for_the_chosen_home(polled: BticinoIntercomCoordinator) -> None:
    """One request carries both settings, and the account's other homes stay out."""
    _make_bnc3(polled.account)

    data = await polled._async_update_data()

    polled.account.async_get_module_configs.assert_awaited_once_with(home_id=HOME_ID, module_ids=[BRIDGE_MAC])
    assert data["configs"] == {BRIDGE_MAC: {"id": BRIDGE_MAC, **CONFIGS}}


async def test_no_config_is_read_without_a_bnc3(polled: BticinoIntercomCoordinator) -> None:
    """Every other model has no such settings, so the request is not made."""
    data = await polled._async_update_data()

    polled.account.async_get_module_configs.assert_not_awaited()
    assert data["configs"] == {}


async def test_a_failed_configs_read_keeps_the_last_configs(polled: BticinoIntercomCoordinator) -> None:
    """The settings are an extra: their endpoint failing must not fail the poll."""
    _make_bnc3(polled.account)
    polled.data = await polled._async_update_data()
    polled.account.async_get_module_configs.side_effect = ApiError(500, "Server down")

    data = await polled._async_update_data()

    assert data["configs"] == {BRIDGE_MAC: {"id": BRIDGE_MAC, **CONFIGS}}
    assert polled._consecutive_transient_errors == 0


async def test_a_config_without_an_id_does_not_fail_the_poll(polled: BticinoIntercomCoordinator) -> None:
    """The settings are not worth losing the whole poll for."""
    _make_bnc3(polled.account)
    polled.account.async_get_module_configs.return_value = {"body": {"home": {"modules": [CONFIGS]}}}

    data = await polled._async_update_data()

    assert BRIDGE_MAC in data["modules"]
    assert BRIDGE_MAC not in data["configs"]


@pytest.mark.parametrize("read", ["async_get_home_status", "async_get_events", "async_get_module_configs"])
async def test_a_rejected_login_reaches_reauth_from_every_read(polled: BticinoIntercomCoordinator, read: str) -> None:
    """Only outages are tolerated; rejected credentials need the user."""
    _make_bnc3(polled.account)
    getattr(polled.account, read).side_effect = AuthError("Bad credentials")

    with (
        patch("custom_components.bticino_intercom.auth.async_clear_tokens", new_callable=AsyncMock),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await polled._async_update_data()


async def test_a_refused_token_is_an_outage_and_no_wrong_password(polled: BticinoIntercomCoordinator) -> None:
    """The library renewed it already and the login worked: the cloud is unwell, the password is fine."""
    polled.data = await polled._async_update_data()
    for read in ("async_get_home_status", "async_get_events"):
        getattr(polled.account, read).side_effect = ApiError(403, "Invalid access token")

    assert await polled._async_update_data() is polled.data
    assert polled._consecutive_transient_errors == 1


async def test_states_survive_a_status_that_could_not_be_read(polled: BticinoIntercomCoordinator, freezer) -> None:
    """A new topology says nothing about them: a light that is on must not turn off."""
    status = polled.account.async_get_home_status
    status.return_value = {"body": {"home": {"modules": [{"id": STAIRCASE_LIGHT_ID, "status": "on"}]}}}
    polled.data = await polled._async_update_data()
    assert polled.data["modules"][STAIRCASE_LIGHT_ID]["status"] == "on"

    freezer.tick(TOPOLOGY_REFRESH_INTERVAL)
    for module in polled.account.homes[HOME_ID].modules:
        module.raw_data = {key: value for key, value in module.raw_data.items() if key != "status"}
    status.side_effect = ApiError(500, "Server down")
    data = await polled._async_update_data()

    assert polled.account.async_update_topology.await_count == 2
    assert data["modules"][STAIRCASE_LIGHT_ID]["status"] == "on"


async def test_a_poll_leaves_the_librarys_objects_alone(polled: BticinoIntercomCoordinator) -> None:
    """What was written into them would be lost with the next topology."""
    polled.account.async_get_home_status.return_value = {
        "body": {"home": {"modules": [{"id": BRIDGE_MAC, "firmware_name": "9.9.9"}]}}
    }

    data = await polled._async_update_data()

    assert data["modules"][BRIDGE_MAC]["firmware_name"] == "9.9.9"
    bridge = next(m for m in polled.account.homes[HOME_ID].modules if m.id == BRIDGE_MAC)
    assert bridge.raw_data["firmware_name"] == "1.2.3"
    [device] = dr.async_entries_for_config_entry(dr.async_get(polled.hass), polled.entry.entry_id)
    assert device.sw_version == "9.9.9"


async def test_the_relay_servers_are_renewed_with_the_topology(polled: BticinoIntercomCoordinator, freezer) -> None:
    """Their passwords expire; one failed read is made good at the next poll."""
    turn = polled.account.async_get_turn_servers
    turn.side_effect = ApiError(503, "Unavailable")
    polled.data = await polled._async_update_data()
    assert polled.turn_servers is None
    assert polled._consecutive_transient_errors == 0

    turn.side_effect = [[{"urls": ["turn:a"]}], [{"urls": ["turn:b"]}]]
    await polled._async_update_data()
    await polled._async_update_data()
    assert polled.turn_servers == [{"urls": ["turn:a"]}]

    freezer.tick(TOPOLOGY_REFRESH_INTERVAL)
    await polled._async_update_data()
    assert polled.turn_servers == [{"urls": ["turn:b"]}]

    turn.side_effect = [ApiError(503, "Unavailable"), [{"urls": ["turn:c"]}]]
    freezer.tick(TOPOLOGY_REFRESH_INTERVAL)
    await polled._async_update_data()
    assert polled.turn_servers == [{"urls": ["turn:b"]}]
    await polled._async_update_data()
    assert polled.turn_servers == [{"urls": ["turn:c"]}]


@pytest.mark.parametrize(("failed", "polls"), [(0, 1), (1, 0), (MAX_CONSECUTIVE_TRANSIENT_ERRORS, 1)])
async def test_a_ring_during_an_outage_does_not_count_against_the_lock(
    polled: BticinoIntercomCoordinator, ws_rtc_offer, failed: int, polls: int
) -> None:
    """Every push asks for a poll, and three failed ones make the lock unavailable with the visitor waiting."""
    polled._consecutive_transient_errors = failed
    with patch.object(polled, "async_request_refresh", AsyncMock()) as refresh:
        await polled._handle_websocket_message(ws_rtc_offer)
        await polled.hass.async_block_till_done()
    assert refresh.await_count == polls


async def test_a_poll_does_not_wait_for_the_pictures(
    polled: BticinoIntercomCoordinator, mock_events_history: list[dict[str, Any]]
) -> None:
    """The first poll is part of the setup: a slow picture server must not keep the lock away."""
    now = dt_util.utcnow().timestamp()
    mock_events_history[0]["time"] = now
    never = asyncio.Event()

    async def download(**_: Any) -> None:
        await never.wait()

    polled.history = MagicMock()
    polled.history.get_event.return_value = None
    polled.history.async_record_call = AsyncMock(side_effect=download)

    async with asyncio.timeout(1):
        await polled._async_update_data()
        await asyncio.sleep(0)
        await polled._async_update_data()

    polled.history.async_record_call.assert_awaited_once()  # and a second one does not pile up
    polled._backfill_task.cancel()


async def test_a_module_that_was_missing_at_setup_gets_its_entities(
    polled: BticinoIntercomCoordinator, freezer, ws_rtc_offer
) -> None:
    """The cloud can leave the lock out of its answer just when the entities are created."""
    modules = polled.account.homes[HOME_ID].modules
    lock = next(module for module in modules if module.id == DOORLOCK_ID)
    modules.remove(lock)
    polled.data = {}
    with patch.object(polled.hass.config_entries, "async_schedule_reload") as reload:
        polled.data = await polled._async_update_data()
        polled.data = await polled._async_update_data()
        reload.assert_not_called()

        modules.append(lock)
        await polled._process_websocket_event(ws_rtc_offer)
        polled.data = await polled._async_update_data()
        reload.assert_not_called()  # it would cut the call off

        polled.reject_call(polled.active_call)
        polled.data = await polled._async_update_data()
        polled.data = await polled._async_update_data()
        reload.assert_called_once_with(polled.entry.entry_id)


def _status_with_clock(time_server: int, bridge_timestamp: int) -> dict[str, Any]:
    """Build a homestatus answer with server time and a bridge timestamp."""
    return {
        "status": "ok",
        "time_server": time_server,
        "body": {"home": {"modules": [{"id": BRIDGE_MAC, "timestamp": bridge_timestamp, "reachable": True}]}},
    }


def _call_event(ts: int, expires_at: int) -> dict[str, Any]:
    """Build one polled call event as returned by getevents."""
    return {
        "id": "evt_clock",
        "type": "outdoor",
        "time": ts,
        "module_id": EXTERNAL_UNIT_ID,
        "subevents": [
            {
                "type": "missed_call",
                "time": ts,
                "session_id": SESSION_ID,
                "snapshot": {"url": "https://example.com/snap.jpg", "expires_at": expires_at},
            }
        ],
    }


async def test_a_bridge_clock_ahead_of_the_server_corrects_polled_events_and_backfill(
    polled: BticinoIntercomCoordinator,
) -> None:
    """Classe 300 EOS can run minutes ahead: polled events and history backfill must not sit in the future."""
    now = int(dt_util.utcnow().timestamp())
    expires_at = now + 86400
    polled.account.async_get_home_status.return_value = _status_with_clock(now, now + 409)
    polled.account.async_get_events.return_value = {"body": {"home": {"events": [_call_event(now + 408, expires_at)]}}}
    polled.history = MagicMock()
    polled.history.get_event.return_value = None
    polled.history.async_record_call = AsyncMock()
    polled.history.async_close_call = AsyncMock()

    data = await polled._async_update_data()
    if polled._backfill_task:
        await polled._backfill_task

    [event] = data["events_history"][HOME_ID]
    assert event["time"] == now - 1
    assert event["subevents"][0]["time"] == now - 1
    assert event["subevents"][0]["snapshot"]["expires_at"] == expires_at
    assert polled.history.async_record_call.await_args.kwargs["event_timestamp"] == now - 1
    assert polled.history.async_close_call.await_args.kwargs["ended_at"] == now - 1


@pytest.mark.parametrize("delta", [-600, -10, 0, 5])
async def test_a_clock_in_the_past_or_on_time_leaves_events_untouched(
    polled: BticinoIntercomCoordinator, delta: int
) -> None:
    """A timestamp in the past only means no recent report; a right clock sees no change at all."""
    now = int(dt_util.utcnow().timestamp())
    polled.account.async_get_home_status.return_value = _status_with_clock(now, now + delta)
    polled.account.async_get_events.return_value = {"body": {"home": {"events": [_call_event(now - 60, now + 86400)]}}}

    data = await polled._async_update_data()

    [event] = data["events_history"][HOME_ID]
    assert event["time"] == now - 60
    assert event["subevents"][0]["time"] == now - 60


async def test_clock_correction_does_not_jump_as_status_ages_across_polls(
    polled: BticinoIntercomCoordinator,
) -> None:
    """The same event must keep the same corrected time on subsequent polls."""
    base = int(dt_util.utcnow().timestamp())
    raw_event = _call_event(base + 408, base + 86400)
    polled.account.async_get_events.return_value = {"body": {"home": {"events": [raw_event]}}}

    # Poll 1: fresh status report, bridge is +409 s ahead.
    polled.account.async_get_home_status.return_value = _status_with_clock(base, base + 409)
    first = (await polled._async_update_data())["events_history"][HOME_ID][0]["time"]
    assert first == base - 1

    # Poll 2: 5 min later, same old status report (lead dropped to +109 s).
    polled.account.async_get_home_status.return_value = _status_with_clock(base + 300, base + 409)
    assert (await polled._async_update_data())["events_history"][HOME_ID][0]["time"] == first

    # Poll 3: 10 min later, new report that is 90 s old when polled (lead +319 s).
    polled.account.async_get_home_status.return_value = _status_with_clock(base + 600, base + 919)
    assert (await polled._async_update_data())["events_history"][HOME_ID][0]["time"] == first

    # Poll 4: 15 min later, fresh report with +3 s jitter (lead +412 s).
    polled.account.async_get_home_status.return_value = _status_with_clock(base + 900, base + 1312)
    assert (await polled._async_update_data())["events_history"][HOME_ID][0]["time"] == first


async def test_clock_correction_clears_when_bridge_clock_is_synced(
    polled: BticinoIntercomCoordinator,
) -> None:
    """When NTP later fixes the bridge's clock, events stop being shifted."""
    base = int(dt_util.utcnow().timestamp())
    polled.account.async_get_home_status.return_value = _status_with_clock(base, base + 409)
    polled.account.async_get_events.return_value = {
        "body": {"home": {"events": [_call_event(base + 408, base + 86400)]}}
    }
    assert (await polled._async_update_data())["events_history"][HOME_ID][0]["time"] == base - 1

    # Bridge syncs NTP: timestamp moves backwards to server time.
    polled.account.async_get_home_status.return_value = _status_with_clock(base + 300, base + 295)
    polled.account.async_get_events.return_value = {
        "body": {"home": {"events": [_call_event(base + 290, base + 86400)]}}
    }
    assert (await polled._async_update_data())["events_history"][HOME_ID][0]["time"] == base + 290


async def test_clock_correction_clears_even_when_sync_happens_after_timestamp_advances(
    polled: BticinoIntercomCoordinator,
) -> None:
    """If NTP fixes the clock long enough later that timestamp never goes backwards, new reports still prove it."""
    base = int(dt_util.utcnow().timestamp())
    polled.account.async_get_home_status.return_value = _status_with_clock(base, base + 409)
    polled.account.async_get_events.return_value = {
        "body": {"home": {"events": [_call_event(base + 408, base + 86400)]}}
    }
    assert (await polled._async_update_data())["events_history"][HOME_ID][0]["time"] == base - 1

    # 10 min later, bridge synced NTP; timestamp > previous (base+409), so first poll cannot yet rule out 409 s.
    polled.account.async_get_home_status.return_value = _status_with_clock(base + 600, base + 595)
    await polled._async_update_data()

    # 5 min later, a new report at base+895 happened after base+600, so lead <= 295 < 409 - tolerance.
    polled.account.async_get_home_status.return_value = _status_with_clock(base + 900, base + 895)
    polled.account.async_get_events.return_value = {
        "body": {"home": {"events": [_call_event(base + 890, base + 86400)]}}
    }
    assert (await polled._async_update_data())["events_history"][HOME_ID][0]["time"] == base + 890
