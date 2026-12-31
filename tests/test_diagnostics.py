"""The diagnostics file ends up on public issues, so nothing in it may point to a person or a place."""

import json
import re
from datetime import UTC, datetime
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bticino_intercom.const import DOMAIN
from custom_components.bticino_intercom.diagnostics import async_get_config_entry_diagnostics

from .conftest import BRIDGE_MAC, EXTERNAL_UNIT_ID, HOME_ID, SESSION_ID

EMAIL = "someone@example.com"
SECRETS = {
    "email": EMAIL,
    "password": "testpass",
    "home name": "Casa Rossi",
    "module name": "Citofono Strada",
    "room name": "Studio Dott. Bianchi",
    "latitude": "45.4642",
    "longitude": "9.1899",
    "altitude": "122.25",
    "country": "Italia",
    "home id": HOME_ID,
    "bridge id": BRIDGE_MAC,
    "module id": EXTERNAL_UNIT_ID,
    "unknown bridge id": "00:03:50:00:00:99",
    "room id": "3735928559",
    "event id": "69ca7a3aeeefc6e8a1cf8cef",
    "session id": SESSION_ID,
    "address": "192.168.1.100",
    "token": "a-token",
    "picture": "example.com",
    "entry id": "01ENTRY",
}


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """An entry as the config flow creates it: the account's email is its unique id."""
    return MockConfigEntry(
        domain=DOMAIN,
        entry_id="01ENTRY",
        title="Casa Rossi",
        unique_id=EMAIL,
        data={"home_id": HOME_ID, "username": EMAIL, "password": "testpass"},
        options={"light_as_lock": False, "history_retention_days": 30},
    )


@pytest.fixture
async def diagnostics(hass: HomeAssistant, mock_setup_entry: MockConfigEntry) -> dict[str, Any]:
    """The diagnostics of an installation with everything the cloud can send."""
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    picture = {"url": "https://example.com/snapshot.jpg?sig=a-token", "expires_at": 1700100000}
    modules = coordinator.data["modules"]
    coordinator.data = {
        "homes": {
            HOME_ID: {
                "id": HOME_ID,
                "name": "Casa Rossi",
                "altitude": 122.25,
                "coordinates": [9.1899, 45.4642],
                "country": "Italia",
                "rooms": [{"id": 3735928559, "name": "Studio Dott. Bianchi", "module_ids": [EXTERNAL_UNIT_ID]}],
                "access_token": "a-token",
            }
        },
        "modules": {**modules, "orphan": {"id": "orphan", "type": "BNDL", "bridge": "00:03:50:00:00:99"}},
        "events_history": {
            HOME_ID: [
                {
                    "id": "69ca7a3aeeefc6e8a1cf8cef",
                    "type": "outdoor",
                    "time": 1700000100,
                    "module_id": EXTERNAL_UNIT_ID,
                    "subevents": [
                        {
                            "type": "missed_call",
                            "message": "Missed call from Citofono Strada",
                            "session_id": SESSION_ID,
                            "snapshot": picture,
                        }
                    ],
                }
            ]
        },
        "configs": {BRIDGE_MAC: {"id": BRIDGE_MAC, "do_not_disturb": {"dnd_enabled": True, "dnd_mode": 3}}},
        "last_event": {
            "type": "incoming_call",
            "timestamp": datetime(2026, 12, 25, tzinfo=UTC),
            "module_id": BRIDGE_MAC,
            "module_name": "Citofono Strada",
            "session_id": SESSION_ID,
            "snapshot_url": "https://example.com/snapshot.jpg",
        },
    }
    return await async_get_config_entry_diagnostics(hass, mock_setup_entry)


@pytest.mark.parametrize("secret", SECRETS)
async def test_nothing_identifies_the_home(diagnostics: dict[str, Any], secret: str) -> None:
    """Neither as a value nor as a dictionary key."""
    assert SECRETS[secret] not in json.dumps(diagnostics, default=str)


async def test_nothing_looks_like_an_address(diagnostics: dict[str, Any]) -> None:
    """No email, URL, MAC or IP address, whatever field it came in."""
    dump = json.dumps(diagnostics, default=str)
    assert not re.search(r"@|://|([0-9a-f]{2}:){5}|\d+\.\d+\.\d+\.\d+", dump, re.IGNORECASE)


async def test_what_support_needs_is_still_there(diagnostics: dict[str, Any]) -> None:
    """Types, firmware, states and counts stay, and the same id reads the same everywhere."""
    data = diagnostics["coordinator_data"]
    by_type: dict[str, list[tuple[str, dict]]] = {}
    for key, module in data["modules"].items():
        by_type.setdefault(module["type"], []).append((key, module))
    [(bridge_key, bridge)] = by_type["BNC1"]

    assert len(data["modules"]) == 6
    assert bridge["variant"] == "BNC1:bnc1_bridge"
    assert bridge["firmware_name"] == "1.2.3"
    assert bridge["reachable"] is True
    assert bridge["wifi_strength"] == 65

    assert bridge["id"] == bridge_key == data["last_event"]["module_id"]
    assert all(unit["bridge"] == bridge_key for _, unit in by_type["BNEU"])
    assert data["configs"][bridge_key]["do_not_disturb"] == {"dnd_enabled": True, "dnd_mode": 3}

    [(home_key, home)] = data["homes"].items()
    assert home["id"] == home_key == diagnostics["config_entry"]["data"]["home_id"]
    [event] = data["events_history"][home_key]
    assert event["module_id"] in data["modules"]
    assert event["subevents"][0]["type"] == "missed_call"
    assert event["subevents"][0]["session_id"] == data["last_event"]["session_id"]
    assert diagnostics["config_entry"]["options"] == {"light_as_lock": False, "history_retention_days": 30}
