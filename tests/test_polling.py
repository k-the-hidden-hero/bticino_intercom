"""Tests for what one 5-minute poll reads, and for what a failed read does to it."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import UpdateFailed
from pybticino.exceptions import ApiError, AuthError

from custom_components.bticino_intercom.const import DOMAIN
from custom_components.bticino_intercom.coordinator import (
    MAX_CONSECUTIVE_TRANSIENT_ERRORS,
    BticinoIntercomCoordinator,
)

from .conftest import BRIDGE_MAC, HOME_ID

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
