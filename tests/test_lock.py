"""Tests for the BTicino lock platform."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.lock import DOMAIN as LOCK_DOMAIN
from homeassistant.components.lock import LockState
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pybticino.exceptions import ApiError
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.bticino_intercom.const import DOMAIN

from .conftest import BRIDGE_MAC, LIGHT_MODULE_ID, LOCK_MODULE_ID


def _get_coordinator(hass: HomeAssistant, entry: MockConfigEntry):
    """Get the coordinator from hass data."""
    return hass.data[DOMAIN][entry.entry_id]["coordinator"]


def _lock_of(hass: HomeAssistant, module_id: str) -> str:
    """Return the lock entity of a module."""
    return next(s.entity_id for s in hass.states.async_all(LOCK_DOMAIN) if s.attributes.get("module_id") == module_id)


async def _call(hass: HomeAssistant, service: str, entity_id: str) -> None:
    await hass.services.async_call(LOCK_DOMAIN, service, {ATTR_ENTITY_ID: entity_id}, blocking=True)
    await hass.async_block_till_done()


async def test_lock_entity_created(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test lock entity is created for door lock module."""
    states = hass.states.async_entity_ids(LOCK_DOMAIN)
    assert len(states) >= 1
    # Find the lock entity (not the light_as_lock one)
    lock_states = [s for s in states if "lock" in s and "light_as_lock" not in s]
    assert len(lock_states) == 1


async def test_lock_initial_state_locked(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test lock entity initial state is locked."""
    entity_id = next(s for s in hass.states.async_entity_ids(LOCK_DOMAIN) if "light_as_lock" not in s)
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == LockState.LOCKED


async def test_lock_unlock_service(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
    mock_account: AsyncMock,
) -> None:
    """Test unlocking the lock via service call."""
    entity_id = next(s for s in hass.states.async_entity_ids(LOCK_DOMAIN) if "light_as_lock" not in s)

    await hass.services.async_call(
        LOCK_DOMAIN,
        "unlock",
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )
    await hass.async_block_till_done()

    # Optimistic update: lock should show as unlocked
    state = hass.states.get(entity_id)
    assert state.state == LockState.UNLOCKED

    # Verify API was called
    mock_account.async_set_module_state.assert_called_once_with(
        home_id=pytest.approx(mock_setup_entry.data["home_id"]),
        module_id=LOCK_MODULE_ID,
        bridge_id=BRIDGE_MAC,
        state={"lock": False},
        timezone=hass.config.time_zone,
    )


async def test_lock_open_service(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
    mock_account: AsyncMock,
) -> None:
    """Test the open service performs a momentary unlatch (lock=False).

    The entity advertises LockEntityFeature.OPEN, so lock.open must be
    implemented; otherwise HA raises NotImplementedError (HTTP 500).
    """
    entity_id = next(s for s in hass.states.async_entity_ids(LOCK_DOMAIN) if "light_as_lock" not in s)

    await hass.services.async_call(
        LOCK_DOMAIN,
        "open",
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state.state == LockState.UNLOCKED

    mock_account.async_set_module_state.assert_called_once_with(
        home_id=mock_setup_entry.data["home_id"],
        module_id=LOCK_MODULE_ID,
        bridge_id=BRIDGE_MAC,
        state={"lock": False},
        timezone=hass.config.time_zone,
    )


async def test_light_as_lock_open_sends_on(
    hass: HomeAssistant,
    mock_setup_entry_light_as_lock: MockConfigEntry,
    mock_account: AsyncMock,
) -> None:
    """Test the open service on light_as_lock sends on=True (no HTTP 500)."""
    all_locks = hass.states.async_entity_ids(LOCK_DOMAIN)
    light_lock_entities = [s for s in all_locks if "luci" in s or "scale" in s]
    assert len(light_lock_entities) == 1
    entity_id = light_lock_entities[0]

    await hass.services.async_call(
        LOCK_DOMAIN,
        "open",
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state.state == LockState.UNLOCKED

    mock_account.async_set_module_state.assert_called_once_with(
        home_id=mock_setup_entry_light_as_lock.data["home_id"],
        module_id=LIGHT_MODULE_ID,
        bridge_id=BRIDGE_MAC,
        state={"on": True},
        timezone=hass.config.time_zone,
    )


async def test_lock_lock_service(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
    mock_account: AsyncMock,
) -> None:
    """Test locking the lock via service call."""
    entity_id = next(s for s in hass.states.async_entity_ids(LOCK_DOMAIN) if "light_as_lock" not in s)

    # First unlock
    await hass.services.async_call(
        LOCK_DOMAIN,
        "unlock",
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )
    await hass.async_block_till_done()

    mock_account.async_set_module_state.reset_mock()

    # Then lock
    await hass.services.async_call(
        LOCK_DOMAIN,
        "lock",
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state.state == LockState.LOCKED

    mock_account.async_set_module_state.assert_called_once_with(
        home_id=mock_setup_entry.data["home_id"],
        module_id=LOCK_MODULE_ID,
        bridge_id=BRIDGE_MAC,
        state={"lock": True},
        timezone=hass.config.time_zone,
    )


@pytest.mark.parametrize("service", ["unlock", "open", "lock"])
@pytest.mark.parametrize("module_id", [LOCK_MODULE_ID, LIGHT_MODULE_ID])
async def test_a_failed_command_is_reported_and_the_state_put_back(
    hass: HomeAssistant,
    mock_setup_entry_light_as_lock: MockConfigEntry,
    mock_account: AsyncMock,
    module_id: str,
    service: str,
) -> None:
    """Nothing moved, so the service call fails and the lock shows what it showed before."""
    entity_id = _lock_of(hass, module_id)
    mock_account.async_set_module_state.side_effect = ApiError(500, "Network error")

    with pytest.raises(HomeAssistantError) as error:
        await _call(hass, service, entity_id)

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "command_failed"
    state = hass.states.get(entity_id)
    assert state.state == LockState.LOCKED
    assert "last_unlocked" not in state.attributes


async def test_an_unlock_that_is_cancelled_is_not_shown_for_ever(hass, mock_setup_entry, mock_account) -> None:
    """An automation in `mode: restart` cancels it while the cloud is still answering."""
    entity_id = _lock_of(hass, LOCK_MODULE_ID)
    asked = asyncio.Event()

    async def slow(**_):
        asked.set()
        await asyncio.Event().wait()

    mock_account.async_set_module_state.side_effect = slow
    lock = next(e for e in hass.data["entity_components"][LOCK_DOMAIN].entities if e.entity_id == entity_id)
    unlock = asyncio.create_task(lock.async_unlock())
    await asked.wait()
    assert hass.states.get(entity_id).state == LockState.UNLOCKED

    unlock.cancel()
    await asyncio.wait({unlock})
    assert hass.states.get(entity_id).state == LockState.LOCKED


@pytest.mark.parametrize("service", ["unlock", "open", "lock"])
async def test_a_lock_without_a_bridge_reports_it(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
    mock_account: AsyncMock,
    service: str,
) -> None:
    """The command names its bridge, so without one there is nothing to send."""
    entity_id = _lock_of(hass, LOCK_MODULE_ID)
    hass.data["entity_components"][LOCK_DOMAIN].get_entity(entity_id)._bridge_id = None

    with pytest.raises(HomeAssistantError) as error:
        await _call(hass, service, entity_id)

    assert error.value.translation_key == "bridge_not_found"
    assert hass.states.get(entity_id).state == LockState.LOCKED
    mock_account.async_set_module_state.assert_not_called()


async def test_lock_extra_attributes(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test lock entity has extra state attributes."""
    entity_id = next(s for s in hass.states.async_entity_ids(LOCK_DOMAIN) if "light_as_lock" not in s)
    state = hass.states.get(entity_id)

    assert state.attributes.get("reachable") is True
    # It was the bridge's boot time, not the last use of the lock.
    assert "last_used" not in state.attributes


async def test_unlocking_records_when(hass: HomeAssistant, mock_setup_entry: MockConfigEntry) -> None:
    """``last_unlocked`` is the time of the last unlock Home Assistant sent."""
    entity_id = _lock_of(hass, LOCK_MODULE_ID)
    await _call(hass, "unlock", entity_id)
    assert hass.states.get(entity_id).attributes["last_unlocked"]


async def test_lock_coordinator_update(
    hass: HomeAssistant,
    mock_setup_entry: MockConfigEntry,
) -> None:
    """Test lock state updates from coordinator data."""
    coordinator = _get_coordinator(hass, mock_setup_entry)
    entity_id = next(s for s in hass.states.async_entity_ids(LOCK_DOMAIN) if "light_as_lock" not in s)

    # Simulate coordinator update with unlocked state
    new_data = dict(coordinator.data)
    new_data["modules"] = dict(new_data["modules"])
    new_data["modules"][LOCK_MODULE_ID] = dict(new_data["modules"][LOCK_MODULE_ID])
    new_data["modules"][LOCK_MODULE_ID]["lock"] = False
    coordinator.async_set_updated_data(new_data)
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state.state == LockState.UNLOCKED


# --- Light as Lock tests ---


async def test_light_as_lock_entity_created(
    hass: HomeAssistant,
    mock_setup_entry_light_as_lock: MockConfigEntry,
) -> None:
    """Test light_as_lock entity is created when option is enabled.

    With light_as_lock=True, we expect 2 lock entities:
    - BticinoLock for the doorlock module
    - BticinoLightAsLock for the staircase light module
    """
    states = hass.states.async_entity_ids(LOCK_DOMAIN)
    assert len(states) == 2


async def test_light_as_lock_unlock_sends_on(
    hass: HomeAssistant,
    mock_setup_entry_light_as_lock: MockConfigEntry,
    mock_account: AsyncMock,
) -> None:
    """Test unlocking light_as_lock sends on=True to the API."""
    # With light_as_lock, there are 2 lock entities. Find the one for the light module.
    all_locks = hass.states.async_entity_ids(LOCK_DOMAIN)
    # The light_as_lock entity has "luci_scale" in its entity_id (from module name)
    light_lock_entities = [s for s in all_locks if "luci" in s or "scale" in s]
    assert len(light_lock_entities) == 1
    entity_id = light_lock_entities[0]

    await hass.services.async_call(
        LOCK_DOMAIN,
        "unlock",
        {ATTR_ENTITY_ID: entity_id},
        blocking=True,
    )
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state.state == LockState.UNLOCKED

    mock_account.async_set_module_state.assert_called_once_with(
        home_id=mock_setup_entry_light_as_lock.data["home_id"],
        module_id=LIGHT_MODULE_ID,
        bridge_id=BRIDGE_MAC,
        state={"on": True},
        timezone=hass.config.time_zone,
    )


async def test_light_as_lock_close_sends_off(
    hass: HomeAssistant,
    mock_setup_entry_light_as_lock: MockConfigEntry,
    mock_account: AsyncMock,
) -> None:
    """Closing turns the relay off: anything else would open the door."""
    entity_id = _lock_of(hass, LIGHT_MODULE_ID)

    await _call(hass, "lock", entity_id)

    assert hass.states.get(entity_id).state == LockState.LOCKED
    mock_account.async_set_module_state.assert_called_once_with(
        home_id=mock_setup_entry_light_as_lock.data["home_id"],
        module_id=LIGHT_MODULE_ID,
        bridge_id=BRIDGE_MAC,
        state={"on": False},
        timezone=hass.config.time_zone,
    )


async def test_light_as_lock_keeps_its_name_and_attributes(
    hass: HomeAssistant,
    mock_setup_entry_light_as_lock: MockConfigEntry,
) -> None:
    """The unique id, the name and the attributes existing dashboards rely on."""
    state = hass.states.get(_lock_of(hass, LIGHT_MODULE_ID))
    entry = er.async_get(hass).async_get(state.entity_id)

    assert entry.unique_id == f"{mock_setup_entry_light_as_lock.entry_id}_light_as_lock_{LIGHT_MODULE_ID}"
    assert entry.original_name == "Luci Scale Lock"
    assert state.attributes["represented_as"] == "lock"
    assert "last_unlocked" not in state.attributes


async def test_a_slow_cloud_does_not_hide_the_opening(hass, mock_setup_entry, freezer: FrozenDateTimeFactory) -> None:
    """The five seconds start when the door opens, not when the button is pressed."""
    coordinator = _get_coordinator(hass, mock_setup_entry)
    entity_id = _lock_of(hass, LOCK_MODULE_ID)

    async def answer_late(**_kwargs) -> None:
        freezer.tick(timedelta(seconds=9))
        async_fire_time_changed(hass)
        coordinator.async_update_listeners()
        await asyncio.sleep(0)

    coordinator.account.async_set_module_state.side_effect = answer_late
    await _call(hass, "unlock", entity_id)
    assert hass.states.get(entity_id).state == LockState.UNLOCKED

    freezer.tick(timedelta(seconds=6))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == LockState.LOCKED


@pytest.mark.parametrize("module_id", [LOCK_MODULE_ID, LIGHT_MODULE_ID])
async def test_the_relock_timer_restarts_with_each_unlock(
    hass: HomeAssistant,
    mock_setup_entry_light_as_lock: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    module_id: str,
) -> None:
    """The lock shows locked again 5 seconds after the last unlock, polls or not."""
    coordinator = _get_coordinator(hass, mock_setup_entry_light_as_lock)
    entity_id = _lock_of(hass, module_id)

    async def _pass(seconds: int) -> str:
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass)
        coordinator.async_update_listeners()
        await hass.async_block_till_done()
        return hass.states.get(entity_id).state

    await _call(hass, "unlock", entity_id)
    assert await _pass(3) == LockState.UNLOCKED
    await _call(hass, "unlock", entity_id)
    assert await _pass(3) == LockState.UNLOCKED
    assert await _pass(3) == LockState.LOCKED
