"""Tests for the diagnostics download."""

import json

from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import JSONEncoder
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bticino_intercom.const import DOMAIN
from custom_components.bticino_intercom.diagnostics import async_get_config_entry_diagnostics


async def test_diagnostics_hold_no_personal_data(hass: HomeAssistant, mock_setup_entry: MockConfigEntry) -> None:
    """The file ends up attached to public issues."""
    username = mock_setup_entry.data["username"]
    hass.config_entries.async_update_entry(mock_setup_entry, unique_id=username, title="Villa Rossi")
    coordinator = hass.data[DOMAIN][mock_setup_entry.entry_id]["coordinator"]
    home_id = coordinator.home_id
    coordinator.data["homes"][home_id] = {
        "id": home_id,
        "name": "Villa Rossi",
        "coordinates": [12.345, 45.678],
        "country": "IT",
    }
    coordinator.data["events_history"] = {
        home_id: [
            {
                "type": "outdoor",
                "subevents": [
                    {
                        "type": "missed_call",
                        "message": "Missed call from Villa Rossi entrance",
                        "snapshot": {"url": "https://pictures.example/1?sig=abc"},
                    }
                ],
            }
        ]
    }
    coordinator.data["last_event"] = {
        "type": "incoming_call",
        "module_name": "Villa Rossi entrance",
        "snapshot_url": "https://pictures.example/2?sig=def",
        "vignette_url": "https://pictures.example/3?sig=ghi",
    }

    diagnostics = await async_get_config_entry_diagnostics(hass, mock_setup_entry)

    text = json.dumps(diagnostics, cls=JSONEncoder)
    for secret in (username, mock_setup_entry.data["password"], "Villa Rossi", "45.678", "pictures.example"):
        assert secret not in text
    # What helps to understand a problem stays
    assert diagnostics["coordinator_data"]["last_event"]["type"] == "incoming_call"
    assert {module["type"] for module in diagnostics["coordinator_data"]["modules"].values()} >= {"BNC1", "BNEU"}
