"""Diagnostics support for BTicino Intercom.

People attach this file to public issues. So a text gets in only when its field
is known to describe the device, and every id becomes a placeholder: the same id
always gets the same one, so that references can still be followed.
"""

from collections.abc import Mapping
from typing import Any

from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN

SAFE_TEXTS = {
    "appliance_type",
    "created_at",
    "disabled_by",
    "domain",
    "firmware_name",
    "hardware_version",
    "modified_at",
    "source",
    "status",
    "type",
    "variant",
    "video_status",
}
PRIVATE_NUMBERS = {"altitude", "coordinates", "latitude", "longitude"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    data = hass.data[DOMAIN][entry.entry_id]["coordinator"].data
    placeholders: dict[str, str] = {}
    for kind in ("home", "module"):
        for number, item_id in enumerate(data[f"{kind}s"], start=1):
            placeholders[item_id] = f"{kind}_{number}"
    return _anonymize({"config_entry": entry.as_dict(), "coordinator_data": data}, "", placeholders)


def _anonymize(value: Any, key: str, placeholders: dict[str, str]) -> Any:
    """Return a copy of a value, found under this key, that points to nobody."""
    if key in PRIVATE_NUMBERS:
        return REDACTED
    if isinstance(value, Mapping):
        return {placeholders.get(k, k): _anonymize(v, k, placeholders) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_anonymize(item, key, placeholders) for item in value]
    if value is None or isinstance(value, bool):
        return value
    if key in ("id", "bridge") or key.endswith(("_id", "_ids")):
        return placeholders.setdefault(str(value), f"id_{len(placeholders) + 1}")
    if isinstance(value, str) and key not in SAFE_TEXTS:
        return placeholders.get(value, REDACTED)
    return value
