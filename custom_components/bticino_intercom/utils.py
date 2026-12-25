"""Utility functions for the BTicino integration."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util.dt import utc_from_timestamp

from .const import SUBTYPE_DOORLOCK, SUBTYPE_EXTERNAL_UNIT, SUBTYPE_STAIRCASE_LIGHT

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity import Entity
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import BticinoIntercomCoordinator

_LOGGER = logging.getLogger(__name__)

_MODULE_TYPE_TO_SUBTYPE = {
    "BNEU": SUBTYPE_EXTERNAL_UNIT,
    "BNDL": SUBTYPE_DOORLOCK,
    "BNSL": SUBTYPE_STAIRCASE_LIGHT,
    "BNVL": SUBTYPE_STAIRCASE_LIGHT,
}

# Variant subtypes that name a module the integration already supports under
# another subtype. The Classe 300X 344742 reports its staircase light as a BNVL
# module with this variant instead of BNSL's bnsl_staircase_light (#103).
_SUBTYPE_ALIASES = {
    "bnvl_video_doorentry_light": SUBTYPE_STAIRCASE_LIGHT,
}


def get_module_subtype(module_data: Mapping[str, Any]) -> str | None:
    """Return a module subtype from its variant or its known module type."""
    variant = module_data.get("variant")
    if isinstance(variant, str):
        _, separator, subtype = variant.partition(":")
        if separator and subtype:
            return _SUBTYPE_ALIASES.get(subtype, subtype)

    module_type = module_data.get("type")
    return _MODULE_TYPE_TO_SUBTYPE.get(module_type) if isinstance(module_type, str) else None


def format_timestamp_iso(timestamp: int | float | datetime | None) -> str | None:
    """Convert various timestamp formats to ISO 8601 string.

    Args:
        timestamp: The timestamp to convert. Can be a datetime object, int/float (Unix timestamp),
                 or None.

    Returns:
        str | None: ISO 8601 formatted string if conversion successful, None otherwise.
    """
    if isinstance(timestamp, datetime):
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        return timestamp.isoformat()
    if isinstance(timestamp, int | float) and timestamp > 0:
        try:
            return utc_from_timestamp(timestamp).isoformat()
        except (TypeError, ValueError):
            _LOGGER.warning("Could not convert timestamp %s to datetime", timestamp)
            return None
    return None


def format_uptime_readable(uptime_seconds: int | None) -> str | None:
    """Convert uptime in seconds to a human-readable string.

    Args:
        uptime_seconds: The uptime in seconds to convert.

    Returns:
        str | None: Human-readable string (e.g. "1 day, 2:30:45") if conversion successful,
                   None if input is None or negative, "Overflow" if value is too large.
    """
    if uptime_seconds is None or uptime_seconds < 0:
        return None
    try:
        return str(timedelta(seconds=uptime_seconds))
    except OverflowError:
        _LOGGER.warning("Uptime value %s is too large to format.", uptime_seconds)
        return "Overflow"


# How the unique ids of the entities that belong to one module begin, after the
# entry id. The module id is what follows.
_MODULE_UNIQUE_ID_KINDS = ("light_as_lock", "light", "lock", "doorbell_event", "webrtc", "call")


def _is_of_missing_module(unique_id: str, entry_id: str, known_modules: Iterable[str]) -> bool:
    """Tell if the entity belongs to a module that is not among the known ones."""
    for kind in _MODULE_UNIQUE_ID_KINDS:
        prefix = f"{entry_id}_{kind}_"
        if unique_id.startswith(prefix):
            return unique_id.removeprefix(prefix) not in known_modules
    return False


def cleanup_orphaned_entities(
    hass: HomeAssistant,
    entry_id: str,
    domain: str,
    current_entities: list[Entity],
    known_modules: Iterable[str] | None = None,
) -> None:
    """Remove registered entities that are no longer created by the platform.

    Call this after building the entity list but before async_add_entities,
    so that stale entities from previous versions are automatically cleaned up.

    With known_modules, the entity of a module that is not among them is kept:
    the cloud can leave modules out of the topology, and they come back later.
    """
    if not current_entities:
        # Zero entities at setup almost always means a degraded cloud
        # response (empty/partial topology), not real module removal.
        # Removing here would permanently delete the user's registered
        # entities on one bad boot (issue #68).
        _LOGGER.warning(
            "Skipping orphaned-entity cleanup for %s: no entities were created this setup",
            domain,
        )
        return

    current_unique_ids = {e.unique_id for e in current_entities}
    ent_reg = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry_id):
        if reg_entry.domain == domain and reg_entry.unique_id not in current_unique_ids:
            if known_modules is not None and _is_of_missing_module(reg_entry.unique_id, entry_id, known_modules):
                _LOGGER.debug("Keeping %s: its module is missing from the topology", reg_entry.entity_id)
                continue
            _LOGGER.info("Removing orphaned %s entity %s (%s)", domain, reg_entry.entity_id, reg_entry.unique_id)
            ent_reg.async_remove(reg_entry.entity_id)


@callback
def async_setup_module_entities(
    coordinator: BticinoIntercomCoordinator,
    domain: str,
    async_add_entities: AddEntitiesCallback,
    create_entity: Callable[[str, dict[str, Any]], Entity | None],
    other_entities: Iterable[Entity] = (),
) -> None:
    """Add the platform's entities, one per module that create_entity accepts.

    The cloud can answer with only part of the modules, also at startup, so a
    module that shows up later gets its entity then, without a reload.
    """
    added: set[str] = set()

    def _new_entities() -> list[Entity]:
        entities = []
        for module_id, module_data in coordinator.data.get("modules", {}).items():
            if module_id in added:
                continue
            if (entity := create_entity(module_id, module_data)) is not None:
                added.add(module_id)
                entities.append(entity)
        return entities

    entities = [*_new_entities(), *other_entities]
    cleanup_orphaned_entities(
        coordinator.hass, coordinator.entry.entry_id, domain, entities, coordinator.data.get("modules", {})
    )
    async_add_entities(entities)

    @callback
    def _add_new_modules() -> None:
        if entities := _new_entities():
            _LOGGER.info("Adding %d %s entities of modules that were missing", len(entities), domain)
            async_add_entities(entities)

    coordinator.entry.async_on_unload(coordinator.async_add_listener(_add_new_modules))
