"""Base entities for BTicino devices."""

from typing import Any, ClassVar

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from pybticino.exceptions import PyBticinoException

from .const import DOMAIN
from .coordinator import BticinoIntercomCoordinator


class BticinoEntity(CoordinatorEntity[BticinoIntercomCoordinator]):
    """Base entity for BTicino devices."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: BticinoIntercomCoordinator, module_id: str) -> None:
        """Initialize the base entity."""
        super().__init__(coordinator)
        self._module_id = module_id
        self._bridge_id = self._module.get("bridge")

    @property
    def _module(self) -> dict[str, Any]:
        """Return the module's last polled data, empty when it is gone."""
        return self.coordinator.data.get("modules", {}).get(self._module_id, {})

    @property
    def device_info(self) -> DeviceInfo:
        """Link to the bridge device, which the coordinator registers and describes."""
        return DeviceInfo(identifiers={(DOMAIN, self.coordinator.main_device_id)})

    def _error(self, translation_key: str, **placeholders: str) -> HomeAssistantError:
        """Return the error a service call shows about this entity."""
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=translation_key,
            translation_placeholders={"name": str(self.name), **placeholders},
        )


class BticinoCommandEntity(BticinoEntity):
    """A module that takes commands: a lock or a light."""

    @property
    def available(self) -> bool:
        """Return True if the module is known and reachable."""
        return super().available and bool(self._module) and self._module.get("reachable", True)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the module's id, and whether the bridge reaches it."""
        attributes = {"module_id": self._module_id, "reachable": self._module.get("reachable")}
        return {key: value for key, value in attributes.items() if value is not None}

    async def _async_send_state(self, state: dict[str, Any]) -> None:
        """Send a state to the module, or raise the reason it did not go through."""
        if not self._bridge_id:
            raise self._error("bridge_not_found")
        try:
            await self.coordinator.account.async_set_module_state(
                home_id=self.coordinator.home_id,
                module_id=self._module_id,
                bridge_id=self._bridge_id,
                state=state,
                timezone=self.hass.config.time_zone,
            )
        except (PyBticinoException, ValueError) as err:
            raise self._error("command_failed", error=str(err)) from err


class BticinoConfigEntity(BticinoEntity):
    """A setting of a BNC3 unit, which the coordinator reads at every poll (#71)."""

    _attr_has_entity_name = False  # Its name starts with the unit's
    _config_key: ClassVar[str]

    @property
    def _config(self) -> dict[str, Any]:
        """Return the setting as last read or written, empty when it is not known."""
        return self.coordinator.data.get("configs", {}).get(self._module_id, {}).get(self._config_key) or {}

    @property
    def available(self) -> bool:
        """Return True if the setting is known."""
        return super().available and bool(self._config)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return which unit the setting belongs to."""
        return {
            "home_id": self.coordinator.home_id,
            "module_id": self._module_id,
            "module_type": self._module.get("type"),
        }

    async def _async_write_config(self, values: dict[str, Any]) -> None:
        """Write the setting and show it at once, or raise the reason it did not go through."""
        coordinator = self.coordinator
        try:
            result = await coordinator.account.async_set_module_configs(
                home_id=coordinator.home_id,
                module_id=self._module_id,
                module_type=self._module["type"],
                configs={self._config_key: values},
            )
        except (PyBticinoException, ValueError) as err:
            raise self._error("command_failed", error=str(err)) from err
        if result.get("status") != "ok":
            raise self._error("command_failed", error=str(result))

        configs = coordinator.data["configs"]
        module = {**configs.get(self._module_id, {}), self._config_key: {**self._config, **values}}
        coordinator.data = {**coordinator.data, "configs": {**configs, self._module_id: module}}
        coordinator.async_update_listeners()
