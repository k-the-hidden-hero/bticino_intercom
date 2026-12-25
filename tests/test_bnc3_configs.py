"""Discovery tests for the BNC3 DND / Professional Studio platforms.

These entities are built from `getconfigs`, an endpoint unrelated to the
topology every other platform uses, and they exist only for BNC3 modules. The
guard that keeps them away from every other installation is the only thing
standing between those users and 670 lines they have no use for, so it is worth
pinning.
"""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.number import DOMAIN as NUMBER_DOMAIN
from homeassistant.components.select import DOMAIN as SELECT_DOMAIN
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pybticino.exceptions import ApiError
from pytest_homeassistant_custom_component.common import MockConfigEntry, mock_restore_cache

from custom_components.bticino_intercom.const import DOMAIN

from .conftest import BRIDGE_MAC, HOME_ID, _setup_integration

OTHER_HOME_ID = "fedcba9876543210fedcba98"
OTHER_BRIDGE_MAC = "00:03:50:00:00:02"
ENTITY_ID_PREFIX = "bticino_intercom_test_home_bticino_intercom"


async def test_no_switch_or_number_without_a_bnc3(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """A 100X home (BNC1 bridge) gets neither platform."""
    ent_reg = er.async_get(hass)
    entries = er.async_entries_for_config_entry(ent_reg, mock_setup_entry.entry_id)
    domains = {entry.domain for entry in entries}

    assert SWITCH_DOMAIN not in domains
    assert NUMBER_DOMAIN not in domains
    assert SELECT_DOMAIN not in domains


async def test_getconfigs_is_not_called_without_a_bnc3(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
    mock_account: AsyncMock,
) -> None:
    """No BNC3 means no config request at all."""
    mock_account.async_get_module_configs.assert_not_called()


async def test_eos_home_gets_neither_platform(
    hass: HomeAssistant,
    mock_setup_entry_eos: MockConfigEntry,
) -> None:
    """Same for a 300 EOS home, whose bridge is BNCX rather than BNC1."""
    ent_reg = er.async_get(hass)
    entries = er.async_entries_for_config_entry(ent_reg, mock_setup_entry_eos.entry_id)
    domains = {entry.domain for entry in entries}

    assert SWITCH_DOMAIN not in domains
    assert NUMBER_DOMAIN not in domains
    assert SELECT_DOMAIN not in domains


# --- A home with a BNC3 ---


@pytest.fixture
def studio_config() -> dict[str, Any]:
    """The Professional Studio config the device reports."""
    return {"ps_enabled": True, "ps_mode": 0}


@pytest.fixture
def bnc3_account(
    mock_account: AsyncMock, mock_modules_data: dict[str, Any], studio_config: dict[str, Any]
) -> AsyncMock:
    """An account with a Classe 300X in the chosen home and another one in a second home."""
    mock_modules_data[BRIDGE_MAC]["type"] = "BNC3"
    other = MagicMock(id=OTHER_BRIDGE_MAC, raw_data={"id": OTHER_BRIDGE_MAC, "type": "BNC3", "name": "Office"})
    mock_account.homes[OTHER_HOME_ID] = MagicMock(id=OTHER_HOME_ID, modules=[other], raw_data={"id": OTHER_HOME_ID})
    configs = {"id": BRIDGE_MAC, "do_not_disturb": {"dnd_mode": 0}, "professional_studio": studio_config}
    mock_account.async_get_module_configs.return_value = {"body": {"home": {"modules": [configs]}}}
    mock_account.async_set_module_configs.return_value = {"status": "ok"}
    return mock_account


@pytest.fixture
async def bnc3_entry(bnc3_account: AsyncMock, mock_setup_entry: MockConfigEntry) -> MockConfigEntry:
    """The integration set up on that account."""
    return mock_setup_entry


def _entity_id(hass: HomeAssistant, domain: str, suffix: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{HOME_ID}_{BRIDGE_MAC}_{suffix}")


async def _switch(hass: HomeAssistant, service: str) -> None:
    entity_id = _entity_id(hass, SWITCH_DOMAIN, "professional_studio")
    await hass.services.async_call(SWITCH_DOMAIN, service, {"entity_id": entity_id}, blocking=True)


async def test_only_the_chosen_home_gets_entities(hass: HomeAssistant, bnc3_entry: MockConfigEntry) -> None:
    """The account's other homes have entries of their own."""
    entries = er.async_entries_for_config_entry(er.async_get(hass), bnc3_entry.entry_id)
    unique_ids = {e.unique_id for e in entries if e.domain in (SWITCH_DOMAIN, NUMBER_DOMAIN, SELECT_DOMAIN)}

    assert unique_ids == {
        f"{HOME_ID}_{BRIDGE_MAC}_{suffix}"
        for suffix in ("dnd_mode", "dnd_duration", "professional_studio", "professional_studio_duration")
    }


async def test_the_entities_keep_their_names(hass: HomeAssistant, bnc3_entry: MockConfigEntry) -> None:
    """The names start with the unit's, and so do the entity ids that dashboards use."""
    entries = er.async_entries_for_config_entry(er.async_get(hass), bnc3_entry.entry_id)

    assert {(e.entity_id, e.original_name) for e in entries if e.domain in (SWITCH_DOMAIN, NUMBER_DOMAIN)} == {
        (f"number.{ENTITY_ID_PREFIX}_do_not_disturb_duration", "BTicino Intercom Do Not Disturb Duration"),
        (f"number.{ENTITY_ID_PREFIX}_professional_studio_duration", "BTicino Intercom Professional Studio Duration"),
        (f"switch.{ENTITY_ID_PREFIX}_professional_studio", "BTicino Intercom Professional Studio"),
    }


async def test_the_poll_reads_the_configs_for_all_the_entities(
    hass: HomeAssistant, bnc3_entry: MockConfigEntry, bnc3_account: AsyncMock
) -> None:
    """Setup and one poll make one request each, whatever the number of entities."""
    assert bnc3_account.async_get_module_configs.await_count == 1

    await hass.data[DOMAIN][bnc3_entry.entry_id]["coordinator"].async_refresh()

    assert bnc3_account.async_get_module_configs.await_count == 2


async def test_studio_entities_appear_once_the_config_can_be_read(
    hass: HomeAssistant,
    bnc3_account: AsyncMock,
    mock_config_entry: MockConfigEntry,
    mock_auth_handler: AsyncMock,
    mock_websocket_client: AsyncMock,
    mock_signaling_client: AsyncMock,
    enable_custom_integrations: None,
) -> None:
    """An error at setup must not cost the entities until the next reload."""
    bnc3_account.async_get_module_configs.side_effect = ApiError(500, "Server down")
    await _setup_integration(
        hass, mock_config_entry, mock_auth_handler, bnc3_account, mock_websocket_client, mock_signaling_client
    )
    assert _entity_id(hass, SWITCH_DOMAIN, "professional_studio") is None

    bnc3_account.async_get_module_configs.side_effect = None
    coordinator = hass.data[DOMAIN][mock_config_entry.entry_id]["coordinator"]
    for _ in range(2):
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert hass.states.get(_entity_id(hass, SWITCH_DOMAIN, "professional_studio")).state == "off"
    assert hass.states.get(_entity_id(hass, NUMBER_DOMAIN, "professional_studio_duration")).state == "60"


async def test_the_switch_writes_the_end_time_and_shows_it_at_once(
    hass: HomeAssistant, bnc3_entry: MockConfigEntry, bnc3_account: AsyncMock, freezer: FrozenDateTimeFactory
) -> None:
    """On lasts as long as the number entity says; off keeps the feature set up."""
    now = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
    freezer.move_to(now)
    number = _entity_id(hass, NUMBER_DOMAIN, "professional_studio_duration")
    await hass.services.async_call(NUMBER_DOMAIN, "set_value", {"entity_id": number, "value": 15}, blocking=True)

    await _switch(hass, "turn_on")

    end = int(now.timestamp() * 1000) + 15 * 60_000
    bnc3_account.async_set_module_configs.assert_awaited_once_with(
        home_id=HOME_ID,
        module_id=BRIDGE_MAC,
        module_type="BNC3",
        configs={
            "professional_studio": {
                "ps_duration": 1,
                "ps_end_time_duration": end,
                "ps_enabled": True,
                "ps_mode": 1,
            }
        },
    )
    state = hass.states.get(_entity_id(hass, SWITCH_DOMAIN, "professional_studio"))
    assert state.state == "on"
    assert state.attributes["ps_end_time_duration"] == end
    assert state.attributes["duration_minutes"] == 15

    await _switch(hass, "turn_off")

    assert bnc3_account.async_set_module_configs.await_args.kwargs["configs"] == {
        "professional_studio": {"ps_enabled": True, "ps_mode": 0}
    }
    assert hass.states.get(_entity_id(hass, SWITCH_DOMAIN, "professional_studio")).state == "off"


async def test_a_failed_switch_is_reported_and_stays_as_it_was(
    hass: HomeAssistant, bnc3_entry: MockConfigEntry, bnc3_account: AsyncMock
) -> None:
    """The service call fails, and the switch still shows what the device does."""
    bnc3_account.async_set_module_configs.side_effect = ApiError(503, "Unavailable")

    with pytest.raises(HomeAssistantError) as error:
        await _switch(hass, "turn_on")

    assert error.value.translation_key == "command_failed"
    assert hass.states.get(_entity_id(hass, SWITCH_DOMAIN, "professional_studio")).state == "off"


async def test_a_studio_turned_off_in_the_app_makes_the_switch_unavailable(
    hass: HomeAssistant, bnc3_entry: MockConfigEntry, studio_config: dict[str, Any]
) -> None:
    """There is nothing to switch until the feature is set up again."""
    studio_config["ps_enabled"] = False
    coordinator = hass.data[DOMAIN][bnc3_entry.entry_id]["coordinator"]
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert hass.states.get(_entity_id(hass, SWITCH_DOMAIN, "professional_studio")).state == "unavailable"


@pytest.fixture
def stored_duration(hass: HomeAssistant) -> None:
    """The duration as Home Assistant saved it at the last shutdown."""
    mock_restore_cache(hass, [State(f"number.{ENTITY_ID_PREFIX}_do_not_disturb_duration", "25")])


async def test_a_duration_survives_a_restart_and_an_outage(
    hass: HomeAssistant, stored_duration: None, bnc3_entry: MockConfigEntry
) -> None:
    """The durations live in Home Assistant: a cloud outage must not hide them, or a restart would lose them."""
    entity_id = _entity_id(hass, NUMBER_DOMAIN, "dnd_duration")
    assert hass.states.get(entity_id).state == "25"

    hass.data[DOMAIN][bnc3_entry.entry_id]["coordinator"].async_set_update_error(ApiError(0, "down"))
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == "25"
