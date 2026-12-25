"""Tests for the entities a setup removes from the registry, and those it leaves alone."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bticino_intercom.const import DOMAIN

from .conftest import LIGHT_MODULE_ID


def _register(hass: HomeAssistant, entry: MockConfigEntry, domain: str, suffix: str) -> str:
    """Register an entity as an earlier setup of this entry did."""
    entry.add_to_hass(hass)
    return (
        er.async_get(hass)
        .async_get_or_create(domain, DOMAIN, f"{entry.entry_id}_{suffix}", config_entry=entry)
        .entity_id
    )


@pytest.fixture
def old_light(hass: HomeAssistant, mock_config_entry_light_as_lock: MockConfigEntry) -> str:
    """The staircase light, from before the light-as-lock option was turned on."""
    return _register(hass, mock_config_entry_light_as_lock, "light", f"light_{LIGHT_MODULE_ID}")


@pytest.fixture
def old_light_as_lock(hass: HomeAssistant, mock_config_entry: MockConfigEntry) -> str:
    """The staircase light's lock, from before the option was turned off."""
    return _register(hass, mock_config_entry, "lock", f"light_as_lock_{LIGHT_MODULE_ID}")


@pytest.fixture
def missing_module_entity(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, request: pytest.FixtureRequest
) -> str:
    """An entity of a module that this boot's topology leaves out."""
    return _register(hass, mock_config_entry, request.param, f"{request.param}_missing")


async def test_the_lock_replaces_the_light(
    hass: HomeAssistant, old_light: str, mock_setup_entry_light_as_lock: MockConfigEntry
) -> None:
    """Turning the option on removes the light that the lock stands for."""
    assert er.async_get(hass).async_get(old_light) is None


async def test_the_light_replaces_the_lock(
    hass: HomeAssistant, old_light_as_lock: str, mock_setup_entry: MockConfigEntry
) -> None:
    """Turning the option off removes the lock that stood for the light."""
    assert er.async_get(hass).async_get(old_light_as_lock) is None


@pytest.mark.parametrize(
    "missing_module_entity", ["lock", "light", "sensor", "binary_sensor", "event", "camera"], indirect=True
)
async def test_a_module_missing_at_setup_keeps_its_entities(
    hass: HomeAssistant, missing_module_entity: str, mock_setup_entry: MockConfigEntry
) -> None:
    """A partial topology at boot must not delete an entity, its name and its settings (#68)."""
    assert er.async_get(hass).async_get(missing_module_entity) is not None
